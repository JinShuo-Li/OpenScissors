"""Tests for chunked/distributed render workers and assembly comparison."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from openscissors.media import probe, render
from openscissors.model import Asset, Clip, Project, Sequence, Track
from openscissors.timing import FrameRange
from openscissors.workers import (
    ADAPTER_CONTRACT,
    COMPARE_FORMAT,
    JOB_FORMAT,
    PROTOCOL_VERSION,
    RENDERER_FINGERPRINT,
    CloudWorkerAdapter,
    InMemoryWorkerAdapter,
    LocalWorker,
    RenderCoordinator,
    WorkerError,
    add_commands,
    assemble_job,
    chunk_cache_key,
    compare_renders,
    execute,
    local_render,
    plan_chunks,
    project_fingerprint,
    safe_relative_path,
    sanitized_environment,
    scoped_path,
    split_chunks,
)

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
requires_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _planning_project() -> Project:
    return Project(
        revision=2,
        assets=(
            Asset(
                id="cam",
                path="media/cam.mkv",
                duration=10,
                streams=("video", "audio"),
            ),
        ),
        sequences=(
            Sequence(
                id="main",
                fps=Fraction(30000, 1001),
                width=64,
                height=48,
                tracks=(
                    Track(
                        id="V1",
                        kind="video",
                        clips=(
                            Clip(
                                id="a",
                                asset="cam",
                                span=FrameRange(start=0, end=20),
                            ),
                            Clip(
                                id="b",
                                asset="cam",
                                span=FrameRange(start=20, end=40),
                                source_in=Fraction(1),
                                transition={"kind": "dissolve", "frames": 6},
                            ),
                        ),
                    ),
                    Track(
                        id="A1",
                        kind="audio",
                        clips=(
                            Clip(
                                id="tone",
                                asset="cam",
                                span=FrameRange(start=0, end=40),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )


def _job_payload(
    project: Project,
    *,
    job_id: str = "job-test",
    windows: list[FrameRange] | None = None,
    status: str = "completed",
) -> dict:
    sequence = project.sequences[0]
    spans = windows or [
        FrameRange(start=0, end=10),
        FrameRange(start=10, end=20),
    ]
    chunks = []
    for index, span in enumerate(spans):
        key = chunk_cache_key(project, sequence.id, span)
        chunks.append(
            {
                "id": f"c{index:04d}",
                "index": index,
                "span": span.model_dump(mode="json"),
                "frames": span.length,
                "cache_key": key,
                "status": "completed",
                "result": {
                    "path": f"chunks/{key[:2]}/{key}.mkv",
                    "cache_key": key,
                    "frames": span.length,
                },
            }
        )
    return {
        "format": JOB_FORMAT,
        "id": job_id,
        "sequence": sequence.id,
        "status": status,
        "root": ".",
        "project": project.model_dump(mode="json"),
        "project_fingerprint": project_fingerprint(project),
        "chunks": chunks,
    }


# ---------------------------------------------------------------------------
# Planning, cache keys, environment and path safety


def test_split_chunks_frame_aligned_and_windows():
    project = _planning_project()
    sequence = project.sequences[0]
    spans = split_chunks(sequence, chunks=4, avoid_transitions=False)
    assert [(span.start, span.end) for span in spans] == [(0, 10), (10, 20), (20, 30), (30, 40)]
    assert sum(span.length for span in spans) == 40

    fixed = split_chunks(sequence, chunk_frames=15, avoid_transitions=False)
    assert [(span.start, span.end) for span in fixed] == [(0, 15), (15, 30), (30, 40)]

    window = split_chunks(
        sequence,
        chunks=3,
        window=FrameRange(start=2, end=11),
        avoid_transitions=False,
    )
    assert [(span.start, span.end) for span in window] == [(2, 5), (5, 8), (8, 11)]
    assert split_chunks(sequence, chunks=1) == [FrameRange(start=0, end=40)]
    explicit = split_chunks(
        sequence,
        chunk_frames=7,
        window=FrameRange(start=5, end=20),
        avoid_transitions=False,
    )
    assert [(span.start, span.end) for span in explicit] == [(5, 12), (12, 19), (19, 20)]
    assert all(span.length > 0 for span in explicit)


def test_split_chunks_avoids_transition_interior_when_possible():
    project = _planning_project()
    sequence = project.sequences[0]
    naive = split_chunks(sequence, chunks=2, avoid_transitions=False)
    assert naive[0].end == 20
    safe = split_chunks(sequence, chunks=2, avoid_transitions=True)
    assert safe[0].end in (17, 23)
    assert safe[0].end not in (18, 19, 20, 21, 22)
    assert safe[0].length + safe[1].length == 40
    assert safe[1].start == safe[0].end
    assert [span.start for span in safe] == [0, safe[0].end]
    assert safe[-1].end == 40


def test_split_chunks_validation_errors():
    project = _planning_project()
    sequence = project.sequences[0]
    with pytest.raises(ValueError, match="either chunks or chunk_frames"):
        split_chunks(sequence, chunks=2, chunk_frames=4)
    with pytest.raises(ValueError, match="Cannot split an empty sequence"):
        split_chunks(project.sequences[0].model_copy(update={"tracks": ()}))
    with pytest.raises(ValueError, match="more chunks than timeline frames"):
        split_chunks(sequence, chunks=41)
    for value in (0, -1, True, 1.5, "2"):
        with pytest.raises(ValueError, match="chunks must be"):
            split_chunks(sequence, chunks=value)  # type: ignore[arg-type]
    for value in (0, -2, True, 1.5, "3"):
        with pytest.raises(ValueError, match="chunk_frames must be"):
            split_chunks(sequence, chunk_frames=value)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Chunk window exceeds"):
        split_chunks(sequence, window=FrameRange(start=0, end=41))
    with pytest.raises(ValueError):
        split_chunks(sequence, window={"start": 5, "end": 2})


def test_plan_and_cache_keys_are_content_addressed():
    project = _planning_project()
    first = plan_chunks(project, "main", chunks=3)
    second = plan_chunks(project, "main", chunks=3)
    assert first == second
    assert [item["id"] for item in first] == ["c0000", "c0001", "c0002"]
    assert [item["index"] for item in first] == [0, 1, 2]
    assert [item["frames"] for item in first] == [13, 13, 14]
    assert sum(item["frames"] for item in first) == 40
    assert all(len(item["cache_key"]) == 64 for item in first)
    assert all(item["project_fingerprint"] == project_fingerprint(project) for item in first)
    span = FrameRange.model_validate(first[0]["span"])
    key = chunk_cache_key(project, "main", span)
    assert key == first[0]["cache_key"]
    assert chunk_cache_key(project, "main", span, renderer="other") != key
    assert chunk_cache_key(project, "main", FrameRange(start=1, end=14)) != key
    revised = project.model_copy(update={"revision": project.revision + 1})
    assert project_fingerprint(revised) != project_fingerprint(project)
    assert chunk_cache_key(revised, "main", span) != key
    assert plan_chunks(project, "main", chunk_frames=20, avoid_transitions=False)[0]["span"] == {
        "start": 0,
        "end": 20,
    }


def test_sanitized_environment_and_metadata_secrets():
    environment = sanitized_environment(
        {
            "PATH": "/usr/bin",
            "HOME": "/home/user",
            "LANG": "C.UTF-8",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "GITHUB_TOKEN": "ghp_secret",
            "MY_PASSWORD": "pw",
            "RANDOM_EXTRA": "ignored",
            "OPENSCISSORS_PYTHON": "/py",
        },
        extra={
            "SAFE_VALUE": "yes",
            "API_KEY": "bad",
            "auth_token": "bad",
            "SESSION_ID": "bad",
            "PRIVATE_KEY_FILE": "bad",
        },
    )
    assert environment == {
        "HOME": "/home/user",
        "LANG": "C.UTF-8",
        "PATH": "/usr/bin",
        "SAFE_VALUE": "yes",
    }
    assert list(environment) == sorted(environment)
    assert sanitized_environment({}, extra={"NORMAL": "1"}) == {"NORMAL": "1"}

    clock = FakeClock()
    coordinator = RenderCoordinator(Path("/tmp") / "osc-secret-test", clock=clock)
    job = coordinator.create_job(
        _planning_project(),
        chunks=2,
        metadata={
            "label": "public",
            "nested": {"api_key": "secret-value", "safe": 1},
            "password": "hidden",
            "list": [{"token": "x", "kept": True}],
        },
    )["job"]
    assert job["metadata"] == {
        "label": "public",
        "nested": {"safe": 1},
        "list": [{"kept": True}],
    }
    worker = coordinator.register_worker(
        "w-secret",
        metadata={"token": "remove", "team": "render"},
        capabilities={"gpu": True},
    )
    assert worker["worker"]["metadata"] == {"team": "render"}
    assert worker["worker"]["capabilities"] == {"gpu": True}
    state_text = "\n".join(
        path.read_text() for path in coordinator.state_dir.rglob("*.json")
    )
    assert "secret-value" not in state_text
    assert "hidden" not in state_text
    assert "remove" not in state_text
    with pytest.raises(WorkerError) as error:
        coordinator.create_job(_planning_project(), metadata={"bad": math.nan})
    assert error.value.code == "invalid_request"
    with pytest.raises(WorkerError) as error:
        coordinator.create_job(_planning_project(), metadata={"bad": {1, 2}})
    assert error.value.code == "invalid_request"


def test_path_scoping_and_id_validation(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "sub").mkdir()
    (root / "sub" / "file.txt").write_text("ok")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (root / "link").symlink_to(outside)

    assert safe_relative_path("a/b/c.txt") == "a/b/c.txt"
    assert safe_relative_path(Path("sub/file.txt")) == "sub/file.txt"
    for bad in ("", "/abs", "C:/abs", "a\\b", "a/../b", "../x", "a//b", "./a", "a\x00b", "a\nb"):
        with pytest.raises(WorkerError) as error:
            safe_relative_path(bad)
        assert error.value.code == "invalid_path"
    assert scoped_path(root, "sub/file.txt") == (root / "sub" / "file.txt").resolve()
    assert scoped_path(root, "sub/file.txt", must_exist=True).is_file()
    with pytest.raises(FileNotFoundError):
        scoped_path(root, "missing.txt", must_exist=True)
    with pytest.raises(WorkerError) as error:
        scoped_path(root, "link/secret.txt")
    assert error.value.code == "path_escape"

    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock, lease_seconds=10, max_attempts=2)
    project = _planning_project()
    for bad_id in ("../escape", "a/b", "", "bad id", "x" * 200):
        with pytest.raises(WorkerError) as error:
            coordinator.create_job(project, job_id=bad_id)
        assert error.value.code == "invalid_job_id"
    with pytest.raises(WorkerError) as error:
        coordinator.get_job("missing-job")
    assert error.value.code == "job_not_found"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("missing-job", "bad/worker")
    assert error.value.code == "invalid_worker_id"
    coordinator.register_worker("w1")
    created = coordinator.create_job(project, chunks=2, job_id="valid-job")
    with pytest.raises(WorkerError) as error:
        coordinator.create_job(project, chunks=2, job_id="valid-job")
    assert error.value.code == "job_exists"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("valid-job", "w1", chunk_id="bad/chunk")
    assert error.value.code == "invalid_chunk_id"
    # Corrupt state files are rejected rather than parsed as trusted input.
    (coordinator.jobs_dir / "corrupt.json").write_text("{not json")
    with pytest.raises(WorkerError) as error:
        coordinator.get_job("corrupt")
    assert error.value.code == "state_corrupt"
    (coordinator.jobs_dir / "wrong-id.json").write_text(
        json.dumps({"format": JOB_FORMAT, "id": "other"})
    )
    with pytest.raises(WorkerError) as error:
        coordinator.get_job("wrong-id")
    assert error.value.code == "state_corrupt"
    coordinator.workers_path.write_text("{bad")
    with pytest.raises(WorkerError) as error:
        coordinator.register_worker("w2")
    assert error.value.code == "state_corrupt"
    assert created["job"]["id"] == "valid-job"


# ---------------------------------------------------------------------------
# Coordinator lifecycle, leases, protocol and persistence


def _make_job(coordinator: RenderCoordinator, project: Project, **kwargs) -> dict:
    return coordinator.create_job(project, chunks=kwargs.pop("chunks", 2), **kwargs)["job"]


def test_coordinator_claim_progress_heartbeat_complete_lifecycle(tmp_path):
    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock, lease_seconds=10)
    project = _planning_project()
    _make_job(coordinator, project, chunks=2, job_id="life")
    assert coordinator.job_summary("life")["status"] == "queued"
    assert coordinator.job_summary("life")["counts"] == {"pending": 2}

    registered = coordinator.register_worker("w1", name="one", metadata={"team": "a"})
    assert registered["protocol"] == PROTOCOL_VERSION
    assert registered["lease_seconds"] == 10
    assert registered["heartbeat_interval"] == pytest.approx(10 / 3)
    again = coordinator.register_worker("w1", name="renamed")
    assert again["worker"]["registered_at"] == registered["worker"]["registered_at"]
    assert again["worker"]["last_seen"] == clock.value
    assert coordinator.get_worker("w1")["name"] == "renamed"
    assert coordinator.get_worker("missing") is None
    coordinator.register_worker("w2")

    with pytest.raises(WorkerError) as error:
        coordinator.claim("life", "ghost")
    assert error.value.code == "worker_not_registered"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("missing-job", "w1")
    assert error.value.code == "job_not_found"

    first = coordinator.claim("life", "w1")
    chunk = first["chunk"]
    assert chunk["id"] == "c0000"
    assert chunk["attempts"] == 1
    assert chunk["lease_expires"] == clock.value + 10
    assert first["now"] == clock.value
    assert first["job"]["status"] == "running"
    assert coordinator.get_worker("w1")["status"] == "working"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("life", "w2", chunk_id="c0000")
    assert error.value.code == "chunk_already_claimed"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("life", "w2", chunk_id="nope")
    assert error.value.code == "chunk_not_found"

    second = coordinator.claim("life", "w2")
    assert second["chunk"]["id"] == "c0001"
    assert second["chunk"]["attempts"] == 1

    # Progress validation and lease renewal.
    with pytest.raises(WorkerError) as error:
        coordinator.progress("life", "w1", "c0000", rendered=-1)
    assert error.value.code == "invalid_request"
    with pytest.raises(WorkerError) as error:
        coordinator.progress("life", "w1", "c0000", rendered=1, total=999)
    assert error.value.code == "invalid_progress"
    with pytest.raises(WorkerError) as error:
        coordinator.progress("life", "w2", "c0000", rendered=1)
    assert error.value.code == "lease_lost"
    clock.advance(4)
    progress = coordinator.progress(
        "life", "w1", "c0000", rendered=999, total=chunk["frames"], phase="frames"
    )
    assert progress["chunk"]["progress"] == {
        "phase": "frames",
        "rendered": chunk["frames"],
        "total": chunk["frames"],
        "reported_at": clock.value,
    }
    assert progress["chunk"]["lease_expires"] == clock.value + 10
    heartbeat = coordinator.heartbeat("w1", job_id="life")
    assert heartbeat["renewed"] == ["c0000"]
    assert heartbeat["worker"]["last_seen"] == clock.value
    clock.advance(3)
    renewed = coordinator.heartbeat("w2", job_id="life")
    assert renewed["renewed"] == ["c0001"]
    # Heartbeat without a job only touches worker last_seen.
    idle = coordinator.heartbeat("w1")
    assert idle["renewed"] == []
    assert idle["job"] is None
    with pytest.raises(WorkerError) as error:
        coordinator.heartbeat("ghost")
    assert error.value.code == "worker_not_registered"

    # Completion validation, idempotency and conflict handling.
    with pytest.raises(WorkerError) as error:
        coordinator.complete("life", "w2", "c0000", {"path": "x"})
    assert error.value.code == "lease_lost"
    with pytest.raises(WorkerError) as error:
        coordinator.complete("life", "w1", "c0000", {"cache_key": "wrong"})
    assert error.value.code == "cache_key_mismatch"
    with pytest.raises(WorkerError) as error:
        coordinator.complete("life", "w1", "c0000", {"cache_key": chunk["cache_key"], "frames": 999})
    assert error.value.code == "frame_count_mismatch"
    with pytest.raises(WorkerError) as error:
        coordinator.complete("life", "w1", "c0000", ["not", "an", "object"])
    assert error.value.code == "invalid_request"
    result = {
        "path": "chunks/c0000.mkv",
        "cache_key": chunk["cache_key"],
        "frames": chunk["frames"],
        "digest": "a" * 64,
    }
    done = coordinator.complete("life", "w1", "c0000", result)
    assert done["duplicate"] is False
    assert done["chunk"]["status"] == "completed"
    assert done["chunk"]["result"] == result
    assert done["job"]["status"] == "running"
    duplicate = coordinator.complete("life", "w1", "c0000", {"other": 1})
    assert duplicate["duplicate"] is True
    assert duplicate["chunk"]["result"] == result
    with pytest.raises(WorkerError) as error:
        coordinator.complete("life", "w2", "c0000", {})
    assert error.value.code == "already_completed"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("life", "w2", chunk_id="c0000")
    assert error.value.code == "chunk_completed"
    assert coordinator.get_worker("w1")["status"] == "idle"

    final = coordinator.complete(
        "life",
        "w2",
        "c0001",
        {"cache_key": second["chunk"]["cache_key"], "frames": second["chunk"]["frames"]},
    )
    assert final["job"]["status"] == "completed"
    assert final["job"]["counts"] == {"completed": 2}
    exhausted = coordinator.claim("life", "w1")
    assert exhausted["chunk"] is None
    assert exhausted["reason"] == "completed"
    with pytest.raises(WorkerError) as error:
        coordinator.retry("life")
    assert error.value.code == "job_completed"
    with pytest.raises(WorkerError) as error:
        coordinator.cancel("life")
    assert error.value.code == "job_completed"
    with pytest.raises(WorkerError) as error:
        coordinator.record_assembly("life-not-ready", {})
    assert error.value.code == "job_not_found"
    early = _make_job(coordinator, project, chunks=1, job_id="early")
    assert early["status"] == "queued"
    with pytest.raises(WorkerError) as error:
        coordinator.record_assembly("early", {"output": "x"})
    assert error.value.code == "job_not_completed"
    recorded = coordinator.record_assembly("life", {"output": "final.mp4", "frames": 40})
    assert recorded["job"]["assembly"] == {"output": "final.mp4", "frames": 40}

    # New coordinator instance reads the persisted state.
    reopened = RenderCoordinator(tmp_path / "state", clock=clock)
    assert reopened.job_summary("life")["status"] == "completed"
    assert reopened.get_worker("w1")["name"] == "renamed"
    assert [item["id"] for item in reopened.list_jobs()] == ["early", "life"]


def test_coordinator_failure_retry_permanent_and_cancel(tmp_path):
    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock, max_attempts=2)
    project = _planning_project()
    coordinator.register_worker("w1")
    coordinator.register_worker("w2")
    _make_job(coordinator, project, chunks=2, job_id="retry")
    first = coordinator.claim("retry", "w1")["chunk"]
    failed = coordinator.failure("retry", "w1", first["id"], {"code": "decode", "message": "bad frame"})
    assert failed["retry"] is True
    assert failed["chunk"]["status"] == "pending"
    assert failed["chunk"]["last_error"]["code"] == "decode"
    assert failed["chunk"]["attempts"] == 1
    assert failed["job"]["status"] == "running"
    assert coordinator.get_worker("w1")["status"] == "idle"

    reclaimed = coordinator.claim("retry", "w2", chunk_id=first["id"])["chunk"]
    assert reclaimed["attempts"] == 2
    assert reclaimed["claimed_by"] == "w2"
    with pytest.raises(WorkerError) as error:
        coordinator.progress("retry", "w1", first["id"], rendered=1)
    assert error.value.code == "lease_lost"
    permanent = coordinator.failure("retry", "w2", first["id"], "permanent failure")
    assert permanent["retry"] is False
    assert permanent["chunk"]["status"] == "failed"
    assert permanent["chunk"]["last_error"]["message"] == "permanent failure"
    with pytest.raises(WorkerError) as error:
        coordinator.claim("retry", "w1", chunk_id=first["id"])
    assert error.value.code == "chunk_failed"
    with pytest.raises(WorkerError) as error:
        coordinator.failure("retry", "w2", first["id"], "again")
    assert error.value.code == "chunk_not_claimed"

    with pytest.raises(WorkerError) as error:
        coordinator.retry("retry", chunk_id="missing")
    assert error.value.code == "chunk_not_found"
    with pytest.raises(WorkerError) as error:
        coordinator.retry("retry", chunk_id="c0001")
    assert error.value.code == "chunk_not_failed"
    retried = coordinator.retry("retry", chunk_id=first["id"])
    assert retried["retried"] == [first["id"]]
    assert retried["job"]["retries"] == 1
    chunk = next(item for item in retried["job"]["chunks"] if item["id"] == first["id"])
    assert chunk["status"] == "pending"
    assert chunk["attempts"] == 0
    assert chunk["last_error"] is None
    with pytest.raises(WorkerError) as error:
        coordinator.retry("retry", chunk_id=first["id"])
    assert error.value.code == "chunk_not_failed"
    with pytest.raises(WorkerError) as error:
        coordinator.complete("retry", "w1", first["id"], {})
    assert error.value.code == "chunk_not_claimed"

    # Complete both chunks then cancel a fresh running job.
    both_a = coordinator.claim("retry", "w1")["chunk"]
    both_b = coordinator.claim("retry", "w2")["chunk"]
    assert both_a["id"] == "c0000"
    assert both_b["id"] == "c0001"
    coordinator.complete("retry", "w1", both_a["id"], {})
    second_done = coordinator.complete("retry", "w2", both_b["id"], {})
    assert second_done["job"]["status"] == "completed"

    _make_job(coordinator, project, chunks=3, job_id="cancel-me")
    claimed = coordinator.claim("cancel-me", "w1")["chunk"]
    coordinator.complete("cancel-me", "w1", claimed["id"], {})
    claimed2 = coordinator.claim("cancel-me", "w2")["chunk"]
    cancelled = coordinator.cancel("cancel-me", reason="stop now")
    assert cancelled["duplicate"] is False
    assert cancelled["chunks_cancelled"] == 2
    assert cancelled["job"]["status"] == "cancelled"
    assert cancelled["job"]["cancelled_reason"] == "stop now"
    assert cancelled["job"]["counts"] == {"cancelled": 2, "completed": 1}
    assert coordinator.get_worker("w2")["status"] == "idle"
    duplicate_cancel = coordinator.cancel("cancel-me")
    assert duplicate_cancel["duplicate"] is True
    assert duplicate_cancel["chunks_cancelled"] == 0
    for call in (
        lambda: coordinator.progress("cancel-me", "w2", claimed2["id"], rendered=1),
        lambda: coordinator.complete("cancel-me", "w2", claimed2["id"], {}),
        lambda: coordinator.failure("cancel-me", "w2", claimed2["id"], "x"),
        lambda: coordinator.retry("cancel-me"),
    ):
        with pytest.raises(WorkerError) as error:
            call()
        assert error.value.code == "job_cancelled"
    claim_cancelled = coordinator.claim("cancel-me", "w1")
    assert claim_cancelled["chunk"] is None
    assert claim_cancelled["reason"] == "cancelled"

    # Retry all failed chunks at once; no failed chunks left after reset.
    _make_job(coordinator, project, chunks=1, job_id="all-failed")
    coordinator.register_worker("w-fail")
    chunk_fail = coordinator.claim("all-failed", "w-fail")["chunk"]
    coordinator.failure("all-failed", "w-fail", chunk_fail["id"], "boom")
    coordinator.claim("all-failed", "w-fail", chunk_id=chunk_fail["id"])
    coordinator.failure("all-failed", "w-fail", chunk_fail["id"], "boom2")
    assert coordinator.job_summary("all-failed")["status"] == "failed"
    retried_all = coordinator.retry("all-failed")
    assert retried_all["retried"] == [chunk_fail["id"]]
    with pytest.raises(WorkerError) as error:
        coordinator.retry("all-failed")
    assert error.value.code == "nothing_to_retry"


def test_coordinator_stale_lease_reconciliation(tmp_path):
    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock, lease_seconds=5, max_attempts=2)
    project = _planning_project()
    coordinator.register_worker("w1")
    coordinator.register_worker("w2")
    coordinator.register_worker("w3")
    _make_job(coordinator, project, chunks=2, job_id="stale")
    claimed = coordinator.claim("stale", "w1", chunk_id="c0000")["chunk"]
    assert claimed["lease_expires"] == clock.value + 5
    clock.advance(5.5)
    with pytest.raises(WorkerError) as error:
        coordinator.progress("stale", "w1", "c0000", rendered=1)
    assert error.value.code == "lease_expired"
    job = coordinator.get_job("stale")
    chunk = next(item for item in job["chunks"] if item["id"] == "c0000")
    assert chunk["status"] == "pending"
    assert chunk["claimed_by"] is None
    assert chunk["last_error"]["code"] == "lease_expired"
    assert chunk["history"][-1]["event"] == "lease_expired"
    assert job["status"] == "running"

    reclaimed = coordinator.claim("stale", "w2", chunk_id="c0000")["chunk"]
    assert reclaimed["attempts"] == 2
    assert reclaimed["claimed_by"] == "w2"
    with pytest.raises(WorkerError) as error:
        coordinator.complete("stale", "w1", "c0000", {})
    assert error.value.code == "lease_lost"
    clock.advance(6)
    job = coordinator.get_job("stale")
    expired = next(item for item in job["chunks"] if item["id"] == "c0000")
    assert expired["status"] == "failed"
    assert expired["attempts"] == 2
    assert expired["last_error"]["message"] == "Worker lease expired after the maximum number of attempts"
    with pytest.raises(WorkerError) as error:
        coordinator.complete("stale", "w2", "c0000", {})
    assert error.value.code == "lease_expired"

    # A heartbeat renewal prevents expiry across a lease-period boundary.
    _make_job(coordinator, project, chunks=1, job_id="heartbeat-job")
    coordinator.claim("heartbeat-job", "w3")
    clock.advance(3)
    coordinator.heartbeat("w3", job_id="heartbeat-job")
    clock.advance(3)
    progress = coordinator.progress("heartbeat-job", "w3", "c0000", rendered=4)
    assert progress["ok"] is True


def test_protocol_handle_actions_and_errors(tmp_path):
    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock, lease_seconds=10, max_attempts=2)
    project = _planning_project()
    response = coordinator.handle(
        {"action": "register", "worker_id": "proto-w", "name": "proto", "metadata": {"token": "x", "safe": 1}}
    )
    assert response["ok"] is True
    assert response["worker"]["metadata"] == {"safe": 1}
    job = _make_job(coordinator, project, chunks=2, job_id="proto-job")
    assert job["status"] == "queued"
    claimed = coordinator.handle({"action": "claim", "job_id": "proto-job", "worker_id": "proto-w"})
    assert claimed["ok"] is True
    chunk = claimed["chunk"]
    progress = coordinator.handle(
        {
            "type": "progress",
            "job_id": "proto-job",
            "worker_id": "proto-w",
            "chunk_id": chunk["id"],
            "progress": {"rendered": 3, "total": chunk["frames"], "phase": "rendering"},
        }
    )
    assert progress["ok"] is True
    assert progress["chunk"]["progress"]["rendered"] == 3
    heartbeat = coordinator.handle({"action": "heartbeat", "worker_id": "proto-w", "job_id": "proto-job"})
    assert heartbeat["ok"] is True
    assert heartbeat["renewed"] == [chunk["id"]]
    completed = coordinator.handle(
        {
            "action": "complete",
            "job_id": "proto-job",
            "worker_id": "proto-w",
            "chunk_id": chunk["id"],
            "result": {"cache_key": chunk["cache_key"], "frames": chunk["frames"]},
        }
    )
    assert completed["ok"] is True
    status = coordinator.handle({"action": "status", "job_id": "proto-job"})
    assert status["ok"] is True
    assert status["job"]["status"] == "running"
    second = coordinator.handle({"action": "claim", "job_id": "proto-job", "worker_id": "proto-w"})["chunk"]
    failed = coordinator.handle(
        {
            "action": "failure",
            "job_id": "proto-job",
            "worker_id": "proto-w",
            "chunk_id": second["id"],
            "error": "first failure",
        }
    )
    assert failed["ok"] is True
    assert failed["retry"] is True
    assert coordinator.handle({"action": "retry", "job_id": "proto-job"})["ok"] is False
    cancel = coordinator.handle({"action": "cancel", "job_id": "proto-job", "reason": "done"})
    assert cancel["ok"] is True
    assert cancel["job"]["status"] == "cancelled"

    malformed = [
        "not an object",
        {},
        {"action": "unknown"},
        {"action": "claim"},
        {"action": "claim", "job_id": "proto-job", "worker_id": "ghost"},
        {"action": "progress", "job_id": "proto-job", "worker_id": "proto-w"},
    ]
    for message in malformed:
        result = coordinator.handle(message)  # type: ignore[arg-type]
        assert result["ok"] is False
        assert result["protocol"] == PROTOCOL_VERSION
        assert result["error"]["code"].startswith("invalid") or result["error"]["code"] in {
            "worker_not_registered",
            "unknown_action",
        }


# ---------------------------------------------------------------------------
# LocalWorker cache behavior with deterministic fake renderer


def _fake_renderer(calls: list, *, fail: bool = False, missing: bool = False, empty: bool = False):
    def renderer(project, sequence, output, *, root, window, preview, cancelled, overwrite, progress, _intermediate):
        calls.append(
            {
                "sequence": sequence,
                "window": (window.start, window.end),
                "project_revision": project.revision,
                "preview": preview,
                "intermediate": _intermediate,
            }
        )
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("cancelled")
        if progress is not None:
            progress({"phase": "rendering", "rendered": 1, "total": window.length})
        if fail:
            raise RuntimeError("synthetic renderer failure")
        if missing:
            return
        Path(output).write_bytes(b"" if empty else f"chunk-{window.start}-{window.end}".encode())

    return renderer


def test_local_worker_cache_hit_reuse_and_invalidation(tmp_path):
    clock = FakeClock()
    state = tmp_path / "state"
    cache = tmp_path / "cache"
    coordinator = RenderCoordinator(state, clock=clock)
    project = _planning_project()
    job = _make_job(coordinator, project, chunks=3, job_id="cache-job")
    job_record = coordinator.get_job("cache-job")
    chunk = job_record["chunks"][0]
    calls: list = []
    worker = LocalWorker(
        coordinator,
        worker_id="cache-worker",
        root=tmp_path,
        cache_dir=cache,
        renderer=_fake_renderer(calls),
        verify_frames=False,
    )
    assert worker.environment == sanitized_environment()
    result = worker.render_chunk(job_record, chunk)
    assert result["cache_hit"] is False
    assert result["frames"] == chunk["frames"]
    assert result["renderer"] == RENDERER_FINGERPRINT
    cached_path = cache / result["path"]
    assert cached_path.is_file()
    metadata_path = cached_path.with_suffix(".json")
    metadata = json.loads(metadata_path.read_text())
    assert metadata["format"] == "openscissors.chunk-cache/1"
    assert metadata["cache_key"] == chunk["cache_key"]
    assert metadata["frames"] == chunk["frames"]
    assert metadata["digest"] == result["digest"]
    assert metadata["bytes"] == cached_path.stat().st_size
    assert metadata["project_fingerprint"] == job["project_fingerprint"]
    assert calls == [
        {
            "sequence": "main",
            "window": (0, 13),
            "project_revision": 2,
            "preview": False,
            "intermediate": True,
        }
    ]

    hit = worker.render_chunk(job_record, chunk)
    assert hit["cache_hit"] is True
    assert hit["digest"] == result["digest"]
    assert len(calls) == 1

    # A fresh job with the same project content and span reuses the cache key.
    _make_job(coordinator, project, chunks=3, job_id="cache-job-2")
    job2 = coordinator.get_job("cache-job-2")
    hit2 = worker.render_chunk(job2, job2["chunks"][0])
    assert hit2["cache_hit"] is True
    assert len(calls) == 1

    # Cache key mismatch between job chunks and project fingerprint is rejected.
    bad_chunk = {**chunk, "cache_key": "0" * 64}
    with pytest.raises(WorkerError) as error:
        worker.render_chunk(job_record, bad_chunk)
    assert error.value.code == "cache_key_mismatch"
    with pytest.raises(WorkerError) as error:
        worker._chunk_paths(cache, "../escape")
    assert error.value.code == "invalid_cache_key"

    # Tampered cache bytes are ignored and rerendered.
    cached_path.write_bytes(b"tampered")
    rebuilt = worker.render_chunk(job_record, chunk)
    assert rebuilt["cache_hit"] is False
    assert len(calls) == 2
    assert cached_path.read_bytes() == b"chunk-0-13"

    # Corrupt metadata and stale frame counts are also rerendered.
    metadata_path.write_text("{invalid")
    assert worker.render_chunk(job_record, chunk)["cache_hit"] is False
    assert len(calls) == 3
    metadata = json.loads(metadata_path.read_text())
    metadata["frames"] = 999
    metadata_path.write_text(json.dumps(metadata))
    assert worker.render_chunk(job_record, chunk)["cache_hit"] is False
    assert len(calls) == 4

    # A pre-cancelled render is interrupted before invocation.
    class AlreadyCancelled:
        def is_set(self):
            return True

    uncached_chunk = job2["chunks"][1]
    with pytest.raises(InterruptedError):
        worker.render_chunk(job_record, uncached_chunk, cancelled=AlreadyCancelled())
    assert len(calls) == 4


def test_local_worker_failure_cleanup_and_cancellation(tmp_path):
    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock)
    project = _planning_project()
    _make_job(coordinator, project, chunks=1, job_id="fail-job")
    job_record = coordinator.get_job("fail-job")
    chunk = job_record["chunks"][0]
    cache = tmp_path / "cache"

    for kwargs, message in (
        ({"fail": True}, "Chunk render failed"),
        ({"missing": True}, "did not create"),
        ({"empty": True}, "empty chunk"),
    ):
        calls: list = []
        worker = LocalWorker(
            coordinator,
            worker_id="fail-worker",
            root=tmp_path,
            cache_dir=cache,
            renderer=_fake_renderer(calls, **kwargs),
            verify_frames=False,
        )
        with pytest.raises(WorkerError, match=message):
            worker.render_chunk(job_record, chunk)
        leftovers = list((cache / "tmp").iterdir()) if (cache / "tmp").exists() else []
        assert leftovers == []

    # A renderer that reports a frame count mismatch fails verification.
    def bad_frames(project, sequence, output, **kwargs):
        Path(output).write_bytes(b"not a video")

    worker = LocalWorker(
        coordinator,
        worker_id="fail-worker",
        root=tmp_path,
        cache_dir=cache,
        renderer=bad_frames,
        verify_frames=True,
    )
    with pytest.raises(WorkerError):
        worker.render_chunk(job_record, chunk)


def test_local_worker_work_job_max_chunks_and_reuse(tmp_path):
    clock = FakeClock()
    coordinator = RenderCoordinator(tmp_path / "state", clock=clock)
    project = _planning_project()
    _make_job(coordinator, project, chunks=3, job_id="work-job")
    cache = tmp_path / "cache"
    calls: list = []
    worker = LocalWorker(
        coordinator,
        worker_id="work-worker",
        root=tmp_path,
        cache_dir=cache,
        renderer=_fake_renderer(calls),
        verify_frames=False,
    )
    worker.register(capabilities={"backend": "fake"}, metadata={"label": "test"})
    first = worker.work_job("work-job", max_chunks=1)
    assert first["ok"] is True
    assert first["processed"] == 1
    assert first["cache_hits"] == 0
    assert first["reason"] is None
    assert first["job"]["status"] == "running"
    assert len(calls) == 1
    rest = worker.work_job("work-job")
    assert rest["ok"] is True
    assert rest["processed"] == 2
    assert rest["job"]["status"] == "completed"
    assert len(calls) == 3
    assert all(item["status"] == "completed" for item in rest["results"])

    # A new job over identical content reuses every chunk.
    _make_job(coordinator, project, chunks=3, job_id="work-job-2")
    reused = worker.work_job("work-job-2")
    assert reused["ok"] is True
    assert reused["processed"] == 3
    assert reused["cache_hits"] == 3
    assert len(calls) == 3
    assert all(item["cache_hit"] for item in reused["results"])
    assert all(item["result"]["cache_hit"] is True for item in reused["results"])

    # Cancellation before claiming stops cleanly.
    _make_job(coordinator, project, chunks=2, job_id="work-cancel")
    worker2 = LocalWorker(
        coordinator,
        worker_id="work-cancel-worker",
        root=tmp_path,
        cache_dir=cache,
        renderer=_fake_renderer(calls),
        verify_frames=False,
    )
    cancelled = worker2.work_job("work-cancel", cancellation=lambda: True)
    assert cancelled["processed"] == 0
    assert cancelled["reason"] == "local_cancel"
    assert coordinator.job_summary("work-cancel")["status"] == "queued"
    with pytest.raises(ValueError, match="max_chunks"):
        worker.work_job("work-cancel", max_chunks=-1)


# ---------------------------------------------------------------------------
# Real FFmpeg render, assembly and comparison


def _generate_av(tmp_path: Path, name: str, *, rate: str, frames: int, duration: str) -> Project:
    if not HAS_FFMPEG:
        pytest.skip("FFmpeg tools required")
    source = tmp_path / f"{name}.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=red:s=64x48:r={rate}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration}",
            "-frames:v",
            str(frames),
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            str(source),
        ],
        check=True,
    )
    asset = probe(name, source)
    sequence = Sequence(
        id="main",
        fps=Fraction(rate),
        width=64,
        height=48,
        sample_rate=48000,
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(
                        id="picture",
                        asset=asset.id,
                        span=FrameRange(start=0, end=frames),
                    ),
                ),
            ),
            Track(
                id="A1",
                kind="audio",
                clips=(
                    Clip(
                        id="sound",
                        asset=asset.id,
                        span=FrameRange(start=0, end=frames),
                    ),
                ),
            ),
        ),
    )
    return Project(assets=(asset,), sequences=(sequence,))


@requires_ffmpeg
def test_real_chunked_render_cache_assembly_and_compare_24fps(tmp_path):
    project = _generate_av(tmp_path, "r24", rate="24", frames=48, duration="2")
    calls: list = []

    def counting_renderer(*args, **kwargs):
        calls.append(kwargs.get("window"))
        return render(*args, **kwargs)

    joined = tmp_path / "joined.mp4"
    result = local_render(
        project,
        "main",
        joined,
        root=tmp_path,
        state_dir=tmp_path / "state-a",
        cache_dir=tmp_path / "cache",
        chunks=3,
        renderer=counting_renderer,
        job_id="real-24",
    )
    assert result["job_id"] == "real-24"
    assert result["work"]["processed"] == 3
    assert result["work"]["cache_hits"] == 0
    assert len(calls) == 3
    assembly = result["assembly"]
    assert assembly["format"] == "openscissors.assembly/1"
    assert assembly["chunks"] == 3
    assert assembly["frames"] == 48
    assert assembly["probed_frames"] == 48
    assert assembly["fps"] == "24"
    assert assembly["duration"] == pytest.approx(2.0)
    assert assembly["output"] == str(joined.resolve())
    assert assembly["sha256"] == hashlib.sha256(joined.read_bytes()).hexdigest()
    assert joined.is_file() and joined.stat().st_size > 0
    state = json.loads((tmp_path / "state-a" / "jobs" / "real-24.json").read_text())
    assert state["status"] == "completed"
    assert state["assembly"]["output"] == str(joined.resolve())
    cached_chunks = sorted((tmp_path / "cache" / "chunks").rglob("*.mkv"))
    assert len(cached_chunks) == 3
    assert all(path.stat().st_size > 0 for path in cached_chunks)

    continuous = tmp_path / "continuous.mp4"
    render(project, "main", continuous, root=tmp_path, overwrite=True)
    comparison = compare_renders(joined, continuous, sample_frames=8)
    assert comparison["format"] == COMPARE_FORMAT
    assert comparison["ok"] is True
    assert comparison["frame_count"] == {
        "joined": 48,
        "continuous": 48,
        "delta": 0,
        "match": True,
    }
    assert comparison["video_duration"]["match"] is True
    assert comparison["pts"]["match"] is True
    assert comparison["pixels"]["shape_match"] is True
    assert comparison["pixels"]["mean_abs_difference"] <= comparison["pixels"]["tolerance"]
    assert comparison["audio"]["sample_count_match"] is True
    # FFmpeg versions differ in trimming AAC frame padding when decoding to PCM.
    assert 96000 <= comparison["audio"]["joined_samples"] < 96000 + 1024
    assert 96000 <= comparison["audio"]["continuous_samples"] < 96000 + 1024
    assert comparison["audio"]["lag_samples"] == 0
    assert comparison["audio"]["rms_difference"] <= comparison["audio"]["tolerance"]
    assert all(comparison["checks"].values())
    assert comparison["expected_differences"]

    # A second job over the same project reuses all cached chunks, and a
    # corrupted cache file is detected and rerendered.
    second = tmp_path / "reuse.mp4"
    repeated = local_render(
        project,
        "main",
        second,
        root=tmp_path,
        state_dir=tmp_path / "state-b",
        cache_dir=tmp_path / "cache",
        chunks=3,
        renderer=counting_renderer,
    )
    assert repeated["work"]["cache_hits"] == 3
    assert len(calls) == 3
    assert repeated["assembly"]["frames"] == 48

    victim = cached_chunks[0]
    victim.write_bytes(b"corrupted-chunk")
    third = tmp_path / "recovered.mp4"
    repaired = local_render(
        project,
        "main",
        third,
        root=tmp_path,
        state_dir=tmp_path / "state-c",
        cache_dir=tmp_path / "cache",
        chunks=3,
        renderer=counting_renderer,
    )
    assert repaired["work"]["cache_hits"] == 2
    assert len(calls) == 4
    assert repaired["assembly"]["frames"] == 48

    # Tighter tolerances expose the expected lossy-encode differences.
    strict_pixels = compare_renders(
        joined, continuous, pixel_mae_tolerance=-1.0, sample_frames=2
    )
    assert strict_pixels["ok"] is False
    assert strict_pixels["checks"]["pixels"] is False
    strict_audio = compare_renders(joined, continuous, audio_rms_tolerance=-1.0)
    assert strict_audio["ok"] is False
    assert strict_audio["checks"]["audio"] is False
    with pytest.raises(FileNotFoundError):
        compare_renders(tmp_path / "missing.mp4", continuous)


@requires_ffmpeg
def test_real_fractional_fps_render_matches_continuous(tmp_path):
    project = _generate_av(tmp_path, "r2997", rate="30000/1001", frames=30, duration="1.001")
    joined = tmp_path / "joined-2997.mp4"
    result = local_render(
        project,
        "main",
        joined,
        root=tmp_path,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        chunks=4,
        job_id="real-2997",
    )
    assembly = result["assembly"]
    assert assembly["fps"] == "30000/1001"
    assert assembly["frames"] == 30
    assert assembly["probed_frames"] == 30
    assert assembly["duration"] == pytest.approx(30 * 1001 / 30000)
    continuous = tmp_path / "continuous-2997.mp4"
    render(project, "main", continuous, root=tmp_path, overwrite=True)
    comparison = compare_renders(joined, continuous, sample_frames=8)
    assert comparison["ok"] is True
    assert comparison["frame_count"]["joined"] == 30
    assert comparison["frame_count"]["continuous"] == 30
    assert comparison["pts"]["match"] is True
    assert comparison["pts"]["joined"]["first"] == pytest.approx(0.0, abs=1e-4)
    assert comparison["pts"]["joined"]["last"] == pytest.approx(29 * 1001 / 30000, abs=0.01)
    assert comparison["pixels"]["mean_abs_difference"] <= comparison["pixels"]["tolerance"]
    assert comparison["audio"]["sample_count_match"] is True
    assert 48048 <= comparison["audio"]["joined_samples"] < 48048 + 1024
    assert 48048 <= comparison["audio"]["continuous_samples"] < 48048 + 1024
    assert comparison["audio"]["lag_samples"] == 0
    assert comparison["audio"]["rms_difference"] <= comparison["audio"]["tolerance"]


# ---------------------------------------------------------------------------
# Assembly/compare validation and cloud adapters


def test_assemble_job_validation_and_ffmpeg_failure_paths(tmp_path):
    project = _planning_project()
    windows = [
        FrameRange(start=0, end=13),
        FrameRange(start=13, end=26),
        FrameRange(start=26, end=40),
    ]
    cache = tmp_path / "cache"
    job = _job_payload(project, windows=windows)
    for chunk in job["chunks"]:
        path = cache / chunk["result"]["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"fake-chunk-{chunk['id']}".encode())
        chunk["result"]["digest"] = hashlib.sha256(path.read_bytes()).hexdigest()

    with pytest.raises(WorkerError) as error:
        assemble_job({"format": "wrong"}, cache, tmp_path / "out.mp4")
    assert error.value.code == "invalid_request"
    not_ready = json.loads(json.dumps(job))
    not_ready["status"] = "running"
    with pytest.raises(WorkerError) as error:
        assemble_job(not_ready, cache, tmp_path / "out.mp4")
    assert error.value.code == "job_not_completed"
    empty = json.loads(json.dumps(job))
    empty["chunks"] = []
    with pytest.raises(WorkerError) as error:
        assemble_job(empty, cache, tmp_path / "out.mp4")
    assert error.value.code == "invalid_request"
    incomplete = json.loads(json.dumps(job))
    incomplete["chunks"][0]["status"] = "pending"
    with pytest.raises(WorkerError) as error:
        assemble_job(incomplete, cache, tmp_path / "out.mp4")
    assert error.value.code == "chunk_not_completed"
    no_path = json.loads(json.dumps(job))
    no_path["chunks"][0]["result"].pop("path")
    with pytest.raises(WorkerError) as error:
        assemble_job(no_path, cache, tmp_path / "out.mp4")
    assert error.value.code == "invalid_chunk_result"
    traversal = json.loads(json.dumps(job))
    traversal["chunks"][0]["result"]["path"] = "../escape.mkv"
    with pytest.raises(WorkerError) as error:
        assemble_job(traversal, cache, tmp_path / "out.mp4")
    assert error.value.code == "invalid_path"
    missing = json.loads(json.dumps(job))
    missing["chunks"][0]["result"]["path"] = "chunks/00/missing.mkv"
    with pytest.raises(FileNotFoundError):
        assemble_job(missing, cache, tmp_path / "out.mp4")
    bad_key = json.loads(json.dumps(job))
    bad_key["chunks"][0]["cache_key"] = "0" * 64
    with pytest.raises(WorkerError) as error:
        assemble_job(bad_key, cache, tmp_path / "out.mp4")
    assert error.value.code == "cache_key_mismatch"
    bad_digest = json.loads(json.dumps(job))
    bad_digest["chunks"][0]["result"]["digest"] = "0" * 64
    with pytest.raises(WorkerError) as error:
        assemble_job(bad_digest, cache, tmp_path / "out.mp4")
    assert error.value.code == "chunk_digest_mismatch"
    bad_frames = json.loads(json.dumps(job))
    bad_frames["chunks"][0]["result"]["frames"] = 999
    with pytest.raises(WorkerError) as error:
        assemble_job(bad_frames, cache, tmp_path / "out.mp4")
    assert error.value.code == "frame_count_mismatch"
    with pytest.raises(WorkerError) as error:
        assemble_job(
            job,
            cache,
            tmp_path / "missing-ffmpeg.mp4",
            ffmpeg=str(tmp_path / "no-such-ffmpeg"),
        )
    assert error.value.code == "ffmpeg_missing"

    existing = tmp_path / "existing.mp4"
    existing.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        assemble_job(job, cache, existing)
    directory = tmp_path / "directory.mp4"
    directory.mkdir()
    with pytest.raises(IsADirectoryError):
        assemble_job(job, cache, directory, overwrite=True)


def test_in_memory_worker_adapter_lifecycle_and_isolation(tmp_path):
    adapter = InMemoryWorkerAdapter(environment={"API_TOKEN": "secret", "SAFE": "yes"})
    assert isinstance(adapter, CloudWorkerAdapter)
    capabilities = adapter.capabilities()
    assert capabilities["contract"] == ADAPTER_CONTRACT
    assert capabilities["name"] == "memory"
    assert capabilities["deterministic"] is True
    assert "API_TOKEN" not in capabilities["environment_keys"]
    assert "SAFE" in capabilities["environment_keys"]

    project = _planning_project()
    job = _job_payload(project, job_id="adapter-job", windows=[
        FrameRange(start=0, end=10),
        FrameRange(start=10, end=20),
    ])
    submitted = adapter.submit_job(job)
    assert submitted["ok"] is True
    assert submitted["status"] == "queued"
    assert submitted["chunks"] == 2
    assert len(submitted["job_digest"]) == 64
    assert submitted["job_digest"] == submitted["job_digest"].lower()
    assert "API_TOKEN" not in submitted["environment_keys"]
    with pytest.raises(WorkerError) as error:
        adapter.submit_job(job)
    assert error.value.code == "job_exists"
    with pytest.raises(WorkerError) as error:
        adapter.submit_job({"format": "bad"})
    assert error.value.code == "invalid_request"
    assert adapter.job_status("adapter-job")["status"] == "queued"
    assert adapter.job_status("adapter-job")["chunks"][0]["status"] == "pending"
    initial = adapter.collect_results("adapter-job")
    assert initial["ok"] is False
    assert initial["missing_chunks"] == ["c0000", "c0001"]
    with pytest.raises(WorkerError) as error:
        adapter.record_result("adapter-job", "missing", {})
    assert error.value.code == "chunk_not_found"
    with pytest.raises(WorkerError) as error:
        adapter.record_result("unknown", "c0000", {})
    assert error.value.code == "job_not_found"
    adapter.record_result("adapter-job", "c0000", {"path": "a", "secret_token": "drop"})
    running = adapter.job_status("adapter-job")
    assert running["status"] == "running"
    assert running["chunks"][0]["status"] == "completed"
    assert running["chunks"][1]["status"] == "pending"
    partial = adapter.collect_results("adapter-job")
    assert partial["ok"] is False
    assert partial["missing_chunks"] == ["c0001"]
    assert partial["results"]["c0000"] == {"path": "a"}
    adapter.record_result("adapter-job", "c0001", {"path": "b"})
    final = adapter.collect_results("adapter-job")
    assert final["ok"] is True
    assert final["status"] == "completed"
    assert final["missing_chunks"] == []
    assert adapter.job_status("adapter-job")["chunks"][1]["status"] == "completed"

    # Deep-copied snapshots isolate submitted jobs from caller mutation.
    mutable = json.loads(json.dumps(job))
    mutable["id"] = "adapter-mutate"
    mutable_original = json.loads(json.dumps(mutable))
    adapter.submit_job(mutable)
    mutable["chunks"][0]["frames"] = 999
    status = adapter.job_status("adapter-mutate")
    assert status["chunks"][0]["frames"] == mutable_original["chunks"][0]["frames"]

    # Cancellation is idempotent and blocks later results.
    adapter.submit_job({**json.loads(json.dumps(job)), "id": "adapter-cancel"})
    cancelled = adapter.cancel_job("adapter-cancel", reason="user")
    assert cancelled["status"] == "cancelled"
    assert cancelled["duplicate"] is False
    assert adapter.cancel_job("adapter-cancel")["duplicate"] is True
    assert adapter.job_status("adapter-cancel")["status"] == "cancelled"
    assert all(chunk["status"] == "cancelled" for chunk in adapter.job_status("adapter-cancel")["chunks"])
    with pytest.raises(WorkerError) as error:
        adapter.record_result("adapter-cancel", "c0000", {})
    assert error.value.code == "job_cancelled"
    assert adapter.collect_results("adapter-cancel")["ok"] is False
    with pytest.raises(WorkerError) as error:
        adapter.cancel_job("missing")
    assert error.value.code == "job_not_found"

    seen: list = []

    def executor(snapshot: dict, environment: dict) -> dict:
        seen.append((snapshot["id"], environment))
        return {"rendered": snapshot["chunks"][0]["frames"]}

    executed = InMemoryWorkerAdapter(executor=executor, environment={"TOKEN": "drop", "SAFE": "ok"})
    submitted_exec = executed.submit_job(
        {**json.loads(json.dumps(job)), "id": "adapter-exec"},
        environment={"AUTH": "drop", "EXTRA": "kept"},
    )
    assert submitted_exec["status"] == "completed"
    assert submitted_exec["result"] == {"rendered": 10}
    assert len(seen) == 1
    assert seen[0][0] == "adapter-exec"
    executed_env = seen[0][1]
    assert executed_env["EXTRA"] == "kept"
    assert executed_env["SAFE"] == "ok"
    assert "TOKEN" not in executed_env
    assert "AUTH" not in executed_env
    assert all(key not in executed_env for key in ("API_TOKEN", "API_KEY", "SECRET"))
    status_exec = executed.job_status("adapter-exec")
    assert status_exec["status"] == "completed"
    assert all(chunk["status"] == "completed" for chunk in status_exec["chunks"])
    collected = executed.collect_results("adapter-exec")
    assert collected["ok"] is True
    assert collected["results"] == {"executor_result": {"rendered": 10}}

    def exploding_executor(snapshot: dict, environment: dict):
        raise RuntimeError("node lost")

    failing = InMemoryWorkerAdapter(executor=exploding_executor)
    failed = failing.submit_job({**json.loads(json.dumps(job)), "id": "adapter-fail"})
    assert failed["ok"] is False
    assert failed["status"] == "failed"
    assert failed["result"]["error"]["code"] == "adapter_executor_failed"
    failed_status = failing.job_status("adapter-fail")
    assert failed_status["status"] == "failed"
    assert failed_status["error"]["message"] == "node lost"
    assert all(chunk["status"] == "failed" for chunk in failed_status["chunks"])
    assert failing.collect_results("adapter-fail")["ok"] is False
    assert failing.collect_results("adapter-fail")["error"]["code"] == "adapter_executor_failed"


# ---------------------------------------------------------------------------
# Optional CLI helper registration


def test_worker_cli_helpers(tmp_path):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    add_commands(commands)
    store = object()

    env_args = parser.parse_args(
        [
            "worker",
            "env",
            "--set",
            "SAFE=1",
            "--set",
            "API_TOKEN=secret",
            "--set",
            "PLAIN=value",
        ]
    )
    env_result = execute(store, env_args)
    assert env_result["ok"] is True
    assert env_result["environment"]["SAFE"] == "1"
    assert env_result["environment"]["PLAIN"] == "value"
    assert "API_TOKEN" not in env_result["environment"]

    clock = FakeClock()
    state = tmp_path / "state"
    coordinator = RenderCoordinator(state, clock=clock)
    project = _planning_project()
    _make_job(coordinator, project, chunks=2, job_id="cli-job")
    status_args = parser.parse_args(["worker", "status", "--state-dir", str(state), "cli-job"])
    status = execute(store, status_args)
    assert status["ok"] is True
    assert status["job"]["status"] == "queued"
    jobs_args = parser.parse_args(["worker", "jobs", "--state-dir", str(state)])
    jobs = execute(store, jobs_args)
    assert [item["id"] for item in jobs["jobs"]] == ["cli-job"]
    cancel_args = parser.parse_args(
        ["worker", "cancel", "--state-dir", str(state), "cli-job", "--reason", "cli"]
    )
    cancelled = execute(store, cancel_args)
    assert cancelled["job"]["status"] == "cancelled"
    assert cancelled["job"]["cancelled_reason"] == "cli"

    missing_compare = parser.parse_args(
        ["worker", "compare", str(tmp_path / "a.mp4"), str(tmp_path / "b.mp4")]
    )
    with pytest.raises(FileNotFoundError):
        execute(store, missing_compare)

    render_args = parser.parse_args(["worker", "render", str(tmp_path / "out.mp4")])
    assert render_args.worker_action == "render"
    assemble_args = parser.parse_args(
        ["worker", "assemble", "--state-dir", str(state), "cli-job", str(tmp_path / "out.mp4")]
    )
    assert assemble_args.worker_action == "assemble"
    with pytest.raises(ValueError, match="Unknown worker action"):
        execute(store, argparse.Namespace(worker_action="unknown"))
