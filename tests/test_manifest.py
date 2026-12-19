import json
import shutil
import subprocess

import pytest

from openscissors import Asset, FrameRange, Project, Sequence
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.manifest import (
    portable_project,
    record_manifest,
    source_manifest,
    verify,
    write_project,
)
from openscissors.media import probe, render
from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


def _ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])


@pytest.fixture
def project_root(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "media.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=64x48:rate=24:duration=1",
        "-c:v",
        "ffv1",
        path,
    )
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    p = apply(
        p,
        Register(asset=probe("clip", path)),
        AddTrack(track="V", kind="video"),
        Place(track="V", clip={"id": "c", "asset": "clip", "span": {"start": 0, "end": 12}}),
    )
    store = Store(root / "project.osc.json")
    store.create(p)
    return store, root


def test_manifest_records_fingerprints_selection_and_clock(project_root):
    store, root = project_root
    manifest = source_manifest(
        store.load(),
        root,
        selection=FrameRange(start=2, end=8),
        name="promo",
    )
    assert manifest["format"] == "openscissors.manifest/1"
    assert manifest["name"] == "promo"
    assert manifest["selection"] == {"start": 2, "end": 8}
    assert manifest["clock"]["fps"] == "24"
    assert manifest["verified"] is True
    entry = manifest["assets"][0]
    assert entry["id"] == "clip"
    assert entry["online"] and entry["fingerprint"] == entry["expected_fingerprint"]
    recorded = record_manifest(manifest, root / "sources.json")
    assert recorded["output"].endswith("sources.json")
    data = json.loads((root / "sources.json").read_text())
    assert data["assets"][0]["fingerprint"] == entry["fingerprint"]
    with pytest.raises(FileExistsError):
        record_manifest(manifest, root / "sources.json")
    record_manifest(manifest, root / "sources.json", overwrite=True)


def test_verify_detects_modified_and_missing_sources(project_root):
    store, root = project_root
    manifest = source_manifest(store.load(), root)
    assert verify(store.load(), root)["ok"] is True
    assert verify(store.load(), root, manifest)["ok"] is True
    source = root / "media.mkv"
    original = source.read_bytes()
    source.write_bytes(original + b"tamper")
    failed = verify(store.load(), root)
    assert failed["ok"] is False
    entry = failed["assets"][0]
    assert entry["match"] is False
    assert entry["expected_fingerprint"] != entry["actual_fingerprint"]
    source.unlink()
    missing = verify(store.load(), root)
    assert missing["ok"] is False
    assert missing["assets"][0]["online"] is False
    source.write_bytes(original)
    assert verify(store.load(), root)["ok"] is True
    with pytest.raises(ValueError, match="Unsupported manifest"):
        verify(store.load(), root, {"format": "bad"})


def test_portable_project_relocates_relative_media_and_renders(project_root, tmp_path):
    store, root = project_root
    output = root / "portable.osc.json"
    saved, report = portable_project(store.load(), root, output)
    write_project(saved, output)
    assert report["relative"] == [{"id": "clip", "path": "media.mkv"}]
    assert report["external"] == []
    reloaded = Store(output).load()
    assert reloaded.asset("clip").path == "media.mkv"
    assert render(reloaded, "main", root / "out.mp4", root=output.parent).window.length
    # Assets outside the output directory stay absolute and are reported.
    outside = tmp_path / "outside.mkv"
    shutil.copyfile(root / "media.mkv", outside)
    extra = apply(
        store.load(),
        Register(asset=Asset(id="ext", path=str(outside), duration=1, streams=["video"])),
    )
    _, external = portable_project(extra, root, root / "portable2.osc.json")
    assert {entry["id"] for entry in external["external"]} == {"ext"}


def test_cli_manifest_portable_and_verify(project_root, tmp_path, capsys, monkeypatch):
    from openscissors.cli import main

    store, root = project_root
    monkeypatch.chdir(root)
    assert main(["-p", str(store.path), "manifest", "sources.json", "--range", "0", "8"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["manifest"]["selection"] == {"start": 0, "end": 8}
    assert (root / "sources.json").exists()
    assert main(["-p", str(store.path), "verify", "sources.json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert main(["-p", str(store.path), "portable", "release.osc.json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["relative"][0]["path"] == "media.mkv"
    assert (root / "release.osc.json").exists()
    assert main(["-p", str(store.path), "manifest"]) == 0
    assert json.loads(capsys.readouterr().out)["verified"] is True
