"""Directory queue atomic publication, exclusive claims, recovery and retry tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from openscissors.scene.deploy import DirectoryQueueAdapter


def _write_runner(job: dict, work_dir: Path) -> dict:
    output_name = job.get("output_name", "out.bin")
    index = job.get("index", 0)
    data = f"payload:{index}:{job.get('value', '')}".encode()
    (Path(work_dir) / output_name).write_bytes(data)
    return {"output_name": output_name, "frames": 1, "index": index}


def _terminal_counts(root: Path) -> dict[str, int]:
    return {
        name: len(list((root / name).glob("*.json")))
        for name in ("done", "failed", "cancelled")
    }


@pytest.mark.slow
def test_stress_publication_concurrent_readers_drainers_and_idempotency(
    tmp_path: Path,
) -> None:
    root = tmp_path / "stress"
    processed: dict[int, int] = {}
    processed_lock = threading.Lock()

    def counting_runner(job: dict, work_dir: Path) -> dict:
        index = int(job["index"])
        time.sleep(0.0005)
        result = _write_runner(job, work_dir)
        with processed_lock:
            processed[index] = processed.get(index, 0) + 1
        return result

    adapter = DirectoryQueueAdapter(root, auto_run=False, runner=counting_runner)
    parse_errors: list[str] = []
    reader_lock = threading.Lock()
    reader_files = 0
    stop_readers = threading.Event()
    job_total = 100

    def reader() -> None:
        nonlocal reader_files
        while not stop_readers.is_set():
            for directory in ("queue", "done", "failed", "cancelled", "index", "claims"):
                for path in list((root / directory).glob("*.json")):
                    try:
                        text = path.read_text(encoding="utf8")
                    except FileNotFoundError:
                        continue
                    except OSError as exc:  # pragma: no cover - surfaced below
                        parse_errors.append(f"{path.name}: {exc}")
                        continue
                    try:
                        json.loads(text)
                    except json.JSONDecodeError as exc:
                        with reader_lock:
                            parse_errors.append(f"{path.name}: {exc}")
                    else:
                        with reader_lock:
                            reader_files += 1

    readers = [
        threading.Thread(target=reader, daemon=True) for _ in range(2)
    ]
    for thread in readers:
        thread.start()
    job_ids: list[str] = []
    try:
        submitted = []
        for index in range(job_total):
            job = {"index": index, "output_name": f"chunk_{index:03d}.bin"}
            job_id = adapter.submit(job)
            job_ids.append(job_id)
            submitted.append(job_id)
            if len(submitted) % 10 == 0:
                time.sleep(0.001)

        drain_counts: list[int] = []
        drain_lock = threading.Lock()

        def drainer() -> None:
            count = 0
            while True:
                job_id = adapter.drain_once()
                if job_id is None:
                    break
                count += 1
            with drain_lock:
                drain_counts.append(count)

        drainers = [threading.Thread(target=drainer) for _ in range(4)]
        for thread in drainers:
            thread.start()
        for thread in drainers:
            thread.join(timeout=20)
            assert not thread.is_alive()
        assert sum(drain_counts) == job_total
    finally:
        stop_readers.set()
        for thread in readers:
            thread.join(timeout=2)
        assert not [thread for thread in readers if thread.is_alive()]

    assert parse_errors == []
    assert reader_files > 0
    assert processed == {index: 1 for index in range(job_total)}
    assert len(set(job_ids)) == job_total
    counts = _terminal_counts(root)
    assert counts == {"done": job_total, "failed": 0, "cancelled": 0}
    assert list((root / "queue").glob("*.json")) == []
    assert list((root / "claims").glob("*.json")) == []
    assert [path for path in (root / "work").iterdir()] == []
    done_artifacts = {path.stem for path in (root / "done").glob("*.mkv")}
    done_records = {path.stem for path in (root / "done").glob("*.json")}
    assert done_artifacts == done_records == set(job_ids)
    for index, job_id in enumerate(job_ids):
        record = adapter.result(job_id)
        assert record is not None and record["job_id"] == job_id
        assert record["output_name"] == f"chunk_{index:03d}.bin"
        destination = tmp_path / "fetched" / f"{index}.bin"
        assert adapter.fetch(job_id, destination) == destination
        assert destination.read_bytes() == f"payload:{index}:".encode()
    for directory in ("queue", "done", "failed", "cancelled", "claims"):
        leftovers = [
            path.name
            for path in (root / directory).iterdir()
            if path.name.startswith(".") and path.name.endswith(".tmp")
        ]
        assert leftovers == []


def test_idempotent_submission_reuses_completed_and_restarts_failed_or_cancelled(
    tmp_path: Path,
) -> None:
    root = tmp_path / "idempotent"
    adapter = DirectoryQueueAdapter(root, auto_run=False, runner=_write_runner)
    job = {"index": 0, "output_name": "a.bin", "value": 7}
    first = adapter.submit(job)
    duplicate = adapter.submit(dict(job))
    assert duplicate == first
    assert len(list((root / "queue").glob("*.json"))) == 1
    assert adapter.drain_all() == 1
    assert adapter.poll(first) == "done"
    completed = adapter.submit(dict(job))
    assert completed == first
    assert adapter.drain_once() is None
    assert _terminal_counts(root) == {"done": 1, "failed": 0, "cancelled": 0}

    changed = adapter.submit({**job, "value": 8})
    assert changed != first
    assert adapter.drain_all() == 1
    assert _terminal_counts(root) == {"done": 2, "failed": 0, "cancelled": 0}

    keyed = {"index": 1, "output_name": "b.bin", "idempotency_key": "explicit-key"}
    keyed_id = adapter.submit(keyed)
    assert adapter.submit(dict(keyed)) == keyed_id
    assert adapter.drain_all() == 1
    with pytest.raises(ValueError, match="Idempotency key"):
        adapter.submit({**keyed, "index": 2})

    attempts = {"count": 0}

    def flaky(job_data: dict, work_dir: Path) -> dict:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient failure")
        return _write_runner(job_data, work_dir)

    adapter.runner = flaky
    retry_job = {"index": 3, "output_name": "c.bin", "idempotency_key": "retry"}
    failed_id = adapter.submit(retry_job)
    assert adapter.drain_all() == 1
    assert adapter.poll(failed_id) == "failed"
    assert adapter.result(failed_id)["error"].endswith("transient failure")
    retried_id = adapter.submit(dict(retry_job))
    assert retried_id != failed_id
    assert adapter.poll(retried_id) == "queued"
    assert adapter.drain_all() == 1
    assert adapter.poll(retried_id) == "done"
    assert adapter.poll(failed_id) == "failed"
    assert attempts["count"] == 2

    cancel_job = {"index": 4, "output_name": "d.bin", "idempotency_key": "cancel"}
    cancelled_id = adapter.submit(cancel_job)
    adapter.cancel(cancelled_id)
    assert adapter.poll(cancelled_id) == "cancelled"
    cancelled_retry = adapter.submit(dict(cancel_job))
    assert cancelled_retry != cancelled_id
    assert adapter.drain_all() == 1
    assert adapter.poll(cancelled_retry) == "done"
    for job_id in {first, keyed_id, failed_id, retried_id, cancelled_id, cancelled_retry}:
        terminal = sum(
            1
            for name in ("done", "failed", "cancelled")
            if (root / name / f"{job_id}.json").is_file()
        )
        assert terminal == 1


def test_interrupted_producer_claim_recovery_and_dead_pid(
    tmp_path: Path,
) -> None:
    root = tmp_path / "interrupted"
    release = threading.Event()
    attempts = {"count": 0}

    def interrupting(job: dict, work_dir: Path) -> dict:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise KeyboardInterrupt
        release.set()
        return _write_runner(job, work_dir)

    adapter = DirectoryQueueAdapter(
        root,
        auto_run=False,
        runner=interrupting,
        claim_lease_seconds=0.05,
    )
    job = {"index": 0, "output_name": "recovered.bin"}
    job_id = adapter.submit(job)
    with pytest.raises(KeyboardInterrupt):
        adapter.drain_once()
    assert adapter.poll(job_id) == "running"
    assert (root / "claims" / f"{job_id}.json").is_file()
    assert list((root / "work").iterdir()) == []
    assert adapter.drain_once() is None
    assert adapter.poll(job_id) == "running"
    time.sleep(0.08)
    assert adapter.drain_once() == job_id
    assert attempts["count"] == 2
    assert release.is_set()
    assert adapter.poll(job_id) == "done"
    assert not (root / "claims" / f"{job_id}.json").exists()
    assert list((root / "work").iterdir()) == []
    destination = tmp_path / "recovered-out.bin"
    adapter.fetch(job_id, destination)
    assert destination.read_bytes() == b"payload:0:"

    if os.name == "posix":
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=10)
        dead_pid = dead.pid
        dead_root = tmp_path / "dead_pid"
        dead_adapter = DirectoryQueueAdapter(
            dead_root,
            auto_run=False,
            runner=_write_runner,
            claim_lease_seconds=300.0,
        )
        dead_job_id = "job-deadpid00000001"
        dead_job = {"index": 5, "output_name": "dead.bin"}
        claim = {
            "schema_version": 1,
            "job_id": dead_job_id,
            "idempotency_key": None,
            "job": dead_job,
            "claimed_at": time.time(),
            "pid": dead_pid,
            "token": "stale-token",
        }
        (dead_root / "claims" / f"{dead_job_id}.json").write_text(
            json.dumps(claim), encoding="utf8"
        )
        (dead_root / "work" / dead_job_id).mkdir(parents=True, exist_ok=True)
        assert dead_adapter.drain_once() == dead_job_id
        assert dead_adapter.poll(dead_job_id) == "done"
        assert list((dead_root / "work").iterdir()) == []


def test_cancel_race_and_orphan_cleanup(tmp_path: Path) -> None:
    root = tmp_path / "cancel_race"
    started = threading.Event()
    proceed = threading.Event()

    def blocking(job: dict, work_dir: Path) -> dict:
        started.set()
        assert proceed.wait(timeout=5)
        return _write_runner(job, work_dir)

    adapter = DirectoryQueueAdapter(root, auto_run=False, runner=blocking)
    job_id = adapter.submit({"index": 0, "output_name": "cancelled.bin"})
    outcome: dict[str, str | None] = {}

    def worker() -> None:
        outcome["job_id"] = adapter.drain_once()

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(timeout=5)
    assert adapter.poll(job_id) == "running"
    adapter.cancel(job_id)
    assert adapter.poll(job_id) == "cancelled"
    proceed.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert outcome == {"job_id": job_id}
    assert _terminal_counts(root) == {"done": 0, "failed": 0, "cancelled": 1}
    assert list((root / "done").glob("*.mkv")) == []
    assert list((root / "claims").glob("*.json")) == []
    assert list((root / "work").iterdir()) == []
    assert adapter.result(job_id) is None

    orphan_root = tmp_path / "orphans"
    orphan_adapter = DirectoryQueueAdapter(orphan_root, auto_run=False, runner=_write_runner)
    valid_id = orphan_adapter.submit({"index": 1, "output_name": "valid.bin"})
    assert orphan_adapter.drain_all() == 1
    (orphan_root / "done" / "orphan.mkv").write_bytes(b"unpaired")
    (orphan_root / "work" / "orphan-job").mkdir()
    (orphan_root / "work" / "orphan-job" / "partial.bin").write_bytes(b"partial")
    report = orphan_adapter.recover()
    assert report["orphans_removed"] == ["orphan"]
    assert not (orphan_root / "done" / "orphan.mkv").exists()
    assert not (orphan_root / "work" / "orphan-job").exists()
    assert orphan_adapter.poll(valid_id) == "done"
    assert (orphan_root / "done" / f"{valid_id}.mkv").is_file()

    missing_json = tmp_path / "missing_json"
    mismatched = DirectoryQueueAdapter(missing_json, auto_run=False, runner=_write_runner)
    (missing_json / "done" / "ghost.json").write_text(
        json.dumps({"job_id": "ghost"}), encoding="utf8"
    )
    report = mismatched.recover()
    assert report["orphans_removed"] == ["ghost"]
    assert not (missing_json / "done" / "ghost.json").exists()


def test_auto_run_publication_is_visible_and_never_partial(tmp_path: Path) -> None:
    root = tmp_path / "auto"
    adapter = DirectoryQueueAdapter(root, auto_run=True, runner=_write_runner)
    parse_errors: list[str] = []
    seen_done = 0
    for index in range(25):
        job_id = adapter.submit({"index": index, "output_name": f"auto_{index}.bin"})
        assert adapter.poll(job_id) == "done"
        record = adapter.result(job_id)
        assert record is not None and record["index"] == index
        for directory in ("done", "failed", "cancelled"):
            for path in (root / directory).glob("*.json"):
                try:
                    payload = json.loads(path.read_text(encoding="utf8"))
                except json.JSONDecodeError as exc:  # pragma: no cover
                    parse_errors.append(f"{path.name}: {exc}")
                    continue
                assert isinstance(payload, dict)
                if directory == "done":
                    seen_done += 1
                    assert (root / "done" / f"{path.stem}.mkv").is_file()
    assert parse_errors == []
    assert seen_done > 0
    assert list((root / "claims").glob("*.json")) == []
    assert list((root / "work").iterdir()) == []
    assert not any(
        path.name.startswith(".") and path.name.endswith(".tmp")
        for directory in ("queue", "done", "failed", "cancelled")
        for path in (root / directory).iterdir()
    )
