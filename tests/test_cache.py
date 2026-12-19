import json

import pytest

from openscissors import Asset, Project, Sequence
from openscissors.cache import active_job, gc, inventory
from openscissors.store import Store


def _make_store(tmp_path):
    store = Store(tmp_path / "project.osc.json")
    durable = tmp_path / "motion-media"
    durable.mkdir()
    (durable / "ref.mov").write_bytes(b"referenced")
    (durable / "old.mov").write_bytes(b"retained by redo")
    (durable / "orphan.mov").write_bytes(b"unreferenced")
    store.create(
        Project(
            assets=[Asset(id="ref", path="motion-media/ref.mov", duration=1, streams=["video"])],
            sequences=[Sequence(id="main")],
        )
    )
    store.commit(_add_asset("old"))
    store.undo()
    cache = tmp_path / ".osc"
    for name, files in (("frames", ["a.zip", "b.zip"]), ("nested", ["n.mkv"]), ("proxies", ["p.mkv"])):
        directory = cache / name
        directory.mkdir(parents=True)
        for filename in files:
            (directory / filename).write_bytes(b"x" * (10 + len(filename)))
    return store, tmp_path


def _add_asset(name):
    from openscissors.edit import Register

    return Register(
        asset=Asset(id=name, path=f"motion-media/{name}.mov", duration=1, streams=["video"])
    )


def test_inventory_and_dry_run(tmp_path):
    store, root = _make_store(tmp_path)
    report = inventory(store.load(), root)
    assert report["cache"]["frames"]["files"] == 2
    assert report["cache"]["nested"]["files"] == 1
    assert report["durable"]["motion-media"]["files"] == 3
    planned = gc(store, dry_run=True)
    assert planned["dry_run"]
    assert planned["cache"]["frames"]["candidates"] == 2
    assert planned["freed_bytes"] == 0
    assert (root / ".osc" / "frames" / "a.zip").exists()
    assert planned["durable"]["motion-media"]["unreferenced_files"] == 1
    assert planned["durable"]["motion-media"]["referenced_files"] == 2


def test_gc_evicts_cache_before_durable_and_protects_history(tmp_path):
    store, root = _make_store(tmp_path)
    first = gc(store)
    assert first["freed_bytes"] > 0
    assert not list((root / ".osc" / "frames").glob("*.zip"))
    assert not (root / ".osc" / "nested" / "n.mkv").exists()
    assert not (root / ".osc" / "proxies" / "p.mkv").exists()
    # Durable media is untouched unless explicitly requested.
    assert (root / "motion-media" / "ref.mov").exists()
    assert (root / "motion-media" / "old.mov").exists()
    assert (root / "motion-media" / "orphan.mov").exists()
    second = gc(store, durable=True)
    # `ref` is in current; `old` is only in the redo snapshot; both are kept.
    assert (root / "motion-media" / "ref.mov").exists()
    assert (root / "motion-media" / "old.mov").exists()
    assert not (root / "motion-media" / "orphan.mov").exists()
    assert second["durable"]["motion-media"]["deleted_files"] == 1
    assert second["durable"]["motion-media"]["deleted_bytes"] == len(b"unreferenced")


def test_active_job_blocks_destructive_gc(tmp_path):
    store, root = _make_store(tmp_path)
    with active_job(root, "render"):
        report = gc(store, dry_run=True)
        assert report["active_jobs"] and report["active_jobs"][0]["kind"] == "render"
        with pytest.raises(ValueError, match="Active jobs"):
            gc(store)
        assert (root / ".osc" / "frames" / "a.zip").exists()
    # Once the marker is removed, collection proceeds.
    gc(store)
    assert not (root / ".osc" / "frames" / "a.zip").exists()


def test_cli_gc_dry_run_and_durable(tmp_path, capsys, monkeypatch):
    from openscissors.cli import main

    store, root = _make_store(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(["-p", str(store.path), "gc", "--dry-run"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["cache"]["frames"]["candidates"] == 2
    assert (root / ".osc" / "frames" / "a.zip").exists()
    assert main(["-p", str(store.path), "gc", "--durable"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is False
    assert report["freed_bytes"] > 0
    assert not (root / "motion-media" / "orphan.mov").exists()
    assert (root / "motion-media" / "ref.mov").exists()
