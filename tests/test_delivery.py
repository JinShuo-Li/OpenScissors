"""Tests for relinkable delivery bundles, archives and CLI helpers."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from openscissors.captions import Cue, Style
from openscissors.delivery import (
    DELIVERY_FORMAT,
    PREVIEW_FORMAT,
    SELECTION_FORMAT,
    add_commands,
    create_delivery,
    execute,
    extract_archive,
    relink_delivery,
    relink_project,
    resolve_within,
    safe_relative_path,
    verify_delivery,
    write_archive,
)
from openscissors.effects import Card, CardText, Grade, Picture
from openscissors.model import Asset, Clip, Marker, Project, Sequence, Track
from openscissors.timing import FrameRange

FPS = "24"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_project(root: Path) -> Project:
    (root / "media").mkdir(parents=True, exist_ok=True)
    (root / "fonts").mkdir(exist_ok=True)
    (root / "luts").mkdir(exist_ok=True)
    (root / "media" / "a.bin").write_bytes(b"alpha-media-content" * 20)
    (root / "media" / "b.bin").write_bytes(b"beta-media-content" * 15)
    (root / "fonts" / "test.ttf").write_bytes(b"fake-font-bytes")
    (root / "luts" / "look.cube").write_bytes(b"LUT_3D_SIZE 2\n")
    assets = (
        Asset(
            id="a",
            path="media/a.bin",
            duration=10,
            streams=("video", "audio"),
        ),
        Asset(
            id="b",
            path="media/b.bin",
            duration=10,
            streams=("video", "audio"),
        ),
        Asset(
            id="dup",
            path="media/a.bin",
            duration=10,
            streams=("video", "audio"),
        ),
        Asset(id="solid", kind="solid", solid="#112233"),
        Asset(
            id="title",
            kind="card",
            card=Card(lines=(CardText(text="Hello", font_file="fonts/test.ttf"),)),
        ),
    )
    sequence = Sequence(
        id="main",
        fps=24,
        width=64,
        height=48,
        markers=(Marker(id="mk", at=5, text="marker"),),
        cues=(Cue(id="cue1", span=FrameRange(start=2, end=8), text="Hello"),),
        styles=(Style(name="Default", font_file="fonts/test.ttf"),),
        tracks=(
            Track(
                id="V1",
                kind="video",
                clips=(
                    Clip(id="ca", asset="a", span=FrameRange(start=0, end=10)),
                    Clip(
                        id="cb",
                        asset="b",
                        span=FrameRange(start=10, end=20),
                        picture=Picture(grade=Grade(lut="luts/look.cube")),
                    ),
                ),
            ),
            Track(
                id="V2",
                kind="video",
                clips=(
                    Clip(
                        id="solid-clip",
                        asset="solid",
                        span=FrameRange(start=0, end=10),
                    ),
                    Clip(
                        id="card-clip",
                        asset="title",
                        span=FrameRange(start=10, end=15),
                    ),
                ),
            ),
            Track(
                id="A1",
                kind="audio",
                clips=(
                    Clip(id="audio", asset="dup", span=FrameRange(start=0, end=20)),
                ),
            ),
        ),
    )
    return Project(revision=3, assets=assets, sequences=(sequence,))


@pytest.fixture
def workspace(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    project = _make_project(root)
    return root, project


def _fake_preview(project, sequence, output, *, root, window, preview):
    Path(output).write_bytes(
        f"fake-preview:{project.revision}:{sequence}:{window.start}-{window.end}:{preview}".encode()
    )


def test_copy_delivery_is_deterministic_and_content_addressed(workspace, tmp_path):
    root, project = workspace
    out1 = tmp_path / "bundle-one"
    out2 = tmp_path / "bundle-two"
    selection = FrameRange(start=5, end=18)
    first = create_delivery(
        project,
        root,
        out1,
        name="demo",
        selection=selection,
        preview=True,
        preview_renderer=_fake_preview,
    )
    create_delivery(
        project,
        root,
        out2,
        name="demo",
        selection=selection,
        preview=True,
        preview_renderer=_fake_preview,
    )
    assert first["format"] == DELIVERY_FORMAT
    assert first["bundle_format"] == "directory"
    assert first["sha256"] == _sha(out1 / "delivery.json")
    manifest = json.loads((out1 / "delivery.json").read_text())
    assert manifest["format"] == DELIVERY_FORMAT
    assert manifest["name"] == "demo"
    assert manifest["revision"] == 3
    assert manifest["modes"] == {
        "media": "copy",
        "proxies": False,
        "missing_policy": "error",
    }
    assert manifest["selection_file"] == "selection.json"
    assert manifest["sources_manifest"] == "sources.manifest.json"
    assert manifest["preview"] == "preview.json"
    assert "history" not in json.dumps(manifest).lower()
    assert all("undo" not in item["path"].lower() for item in manifest["files"])

    selection_doc = json.loads((out1 / "selection.json").read_text())
    assert selection_doc["format"] == SELECTION_FORMAT
    assert selection_doc["sequence"] == "main"
    assert selection_doc["window"] == {"start": 5, "end": 18}
    assert selection_doc["window_seconds"] == {"start": "5/24", "end": "3/4"}
    assert selection_doc["sampling"] == "half-open frames"

    preview_doc = json.loads((out1 / "preview.json").read_text())
    assert preview_doc["format"] == PREVIEW_FORMAT
    assert preview_doc["frames"] == 13
    assert preview_doc["fps"] == FPS
    assert preview_doc["sha256"] == _sha(out1 / "reference.mp4")
    assert first["preview"]["sha256"] == preview_doc["sha256"]

    media = {entry["asset"]: entry for entry in manifest["media"]}
    assert media["a"]["mode"] == "copy"
    assert media["a"]["path"].startswith("media/")
    assert media["a"]["verified"] is True
    assert media["b"]["verified"] is True
    assert media["solid"]["mode"] == "embedded"
    assert media["title"]["mode"] == "embedded"
    # Two assets pointing at the same bytes share one content-addressed copy.
    assert media["dup"]["path"] == media["a"]["path"]
    assert len(manifest["deduplicated"]) == 1
    assert manifest["deduplicated"][0]["asset"] == "dup"
    assert manifest["deduplicated"][0]["duplicate_of"] == "a"
    assert len({entry["path"] for entry in manifest["media"] if entry["path"]}) == 2

    resources = {(entry["kind"], entry["original_path"]): entry for entry in manifest["resources"]}
    assert ("font", "fonts/test.ttf") in resources
    assert ("lut", "luts/look.cube") in resources
    for entry in resources.values():
        assert entry["status"] == "copied"
        assert entry["bundle_path"].startswith("resources/")
        assert (out1 / entry["bundle_path"]).is_file()

    project_doc = json.loads((out1 / "project.osc.json").read_text())
    assert project_doc["current"]["revision"] == 3
    assert project_doc.get("undo", []) == []
    assert project_doc.get("redo", []) == []
    assert project_doc.get("branches", {}) == {}
    project_files = [
        item["path"] for item in manifest["files"] if item["path"].startswith(("media/", "resources/"))
    ]
    assert project_files == sorted(project_files)
    assert (out1 / "sources.manifest.json").is_file()
    assert (out1 / "checksums.sha256").is_file()

    # Deterministic directory bytes for an identical request.
    def snapshot(directory: Path) -> dict[str, str]:
        return {
            path.relative_to(directory).as_posix(): _sha(path)
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        }

    assert snapshot(out1) == snapshot(out2)

    report = verify_delivery(out1)
    assert report["ok"] is True
    assert report["format"] == DELIVERY_FORMAT
    assert report["files"]["missing"] == []
    assert report["files"]["mismatched"] == []
    assert report["files"]["unexpected"] == []
    assert report["files"]["verified"] == report["files"]["total"]
    assert report["checksums"]["ok"] is True
    assert report["checksums"]["entries"] == len(manifest["files"]) + 1
    assert report["project"]["ok"] is True
    assert report["project"]["revision"] == 3
    assert report["sources_manifest"]["ok"] is True
    assert report["preview"]["match"] is True
    assert all(item["match"] for item in report["media"])
    assert all(item["match"] for item in report["resources"])


def test_archives_are_deterministic_and_verifiable(workspace, tmp_path):
    root, project = workspace
    digests = {}
    for suffix, fmt in [
        ("bundle.zip", "zip"),
        ("bundle.tar", "tar"),
        ("bundle.tar.gz", "tar.gz"),
        ("bundle.tgz", "tgz"),
    ]:
        first = tmp_path / "one" / suffix
        second = tmp_path / "two" / suffix
        result = create_delivery(project, root, first, name="arch")
        repeat = create_delivery(project, root, second, name="arch")
        assert result["bundle_format"] == ("tar.gz" if fmt == "tgz" else fmt)
        assert result["archive"]["format"] == ("tar.gz" if fmt == "tgz" else fmt)
        assert result["sha256"] == repeat["sha256"]
        assert first.read_bytes() == second.read_bytes()
        assert first.stat().st_size == result["archive"]["size"]
        digests[suffix] = result["sha256"]
        destination = tmp_path / "extract" / fmt.replace(".", "_")
        extracted = extract_archive(first, destination)
        assert extracted["count"] == len(result["files"]) + 2
        assert (destination / "delivery.json").is_file()
        assert (destination / "project.osc.json").is_file()
        report = verify_delivery(first)
        assert report["ok"] is True
        assert report["archive"]["format"] == ("tar" if fmt != "zip" else "zip")
        assert report["files"]["unexpected"] == []
        assert verify_delivery(destination)["ok"] is True
    # `.tgz` and `.tar.gz` are the same canonical archive format; zip, tar and
    # gzip-tar have distinct bytes.
    assert digests["bundle.tgz"] == digests["bundle.tar.gz"]
    assert len(set(digests.values())) == 3
    # Explicit archive format overrides output suffix.
    explicit = tmp_path / "explicit.bin"
    result = create_delivery(project, root, explicit, archive="zip", name="arch")
    assert result["bundle_format"] == "zip"
    assert result["archive"]["format"] == "zip"


def test_missing_media_policy_and_source_fingerprint(workspace, tmp_path):
    root, project = workspace
    (root / "media" / "b.bin").unlink()
    with pytest.raises(FileNotFoundError, match="Missing media"):
        create_delivery(project, root, tmp_path / "error")
    assert not (tmp_path / "error").exists()

    result = create_delivery(
        project,
        root,
        tmp_path / "stub",
        missing_policy="stub",
        name="stub",
    )
    assert result["offline_stubs"]
    stub = result["offline_stubs"][0]
    assert stub["asset"] == "b"
    stub_path = tmp_path / "stub" / stub["descriptor"]
    payload = json.loads(stub_path.read_text())
    assert payload["format"] == "openscissors.offline-stub/1"
    assert payload["asset"] == "b"
    assert payload["kind"] == "media"
    assert payload["expected_fingerprint"] is None
    assert payload["duration"] == "10"
    assert payload["streams"] == ["video", "audio"]
    media = {entry["asset"]: entry for entry in result["media"]}
    assert media["b"]["mode"] == "offline-stub"
    assert media["b"]["online"] is False
    report = verify_delivery(tmp_path / "stub")
    assert report["ok"] is False
    by_asset = {item["asset"]: item for item in report["media"]}
    assert by_asset["b"]["status"] == "offline-stub"
    assert by_asset["b"]["stub_valid"] is True
    assert report["offline_stubs"] == result["offline_stubs"]
    assert {"asset": "b", "kind": "offline-stub"} in report["missing_media"]

    # Fingerprint mismatches reject copying when source verification is enabled.
    (root / "media" / "b.bin").write_bytes(b"beta-media-content" * 15)
    actual = _sha(root / "media" / "a.bin")
    mismatched_project = project.model_copy(
        update={
            "assets": tuple(
                asset.model_copy(update={"info": asset.info.model_copy(update={"fingerprint": "0" * 64})})
                if asset.id == "a"
                else asset
                for asset in project.assets
            )
        }
    )
    with pytest.raises(ValueError, match="Source fingerprint mismatch"):
        create_delivery(mismatched_project, root, tmp_path / "mismatch")
    allowed = create_delivery(
        mismatched_project,
        root,
        tmp_path / "mismatch-allowed",
        verify_sources_on_copy=False,
    )
    media_a = {entry["asset"]: entry for entry in allowed["media"]}["a"]
    assert media_a["verified_against_expected"] is False
    assert media_a["sha256"] == actual


def test_reference_delivery_relinks_after_move(workspace, tmp_path):
    root, project = workspace
    bundle = tmp_path / "ref-bundle"
    result = create_delivery(
        project,
        root,
        bundle,
        media="reference",
        preview=True,
        preview_renderer=_fake_preview,
    )
    assert result["media"]
    manifest = json.loads((bundle / "delivery.json").read_text())
    by_asset = {entry["asset"]: entry for entry in manifest["media"]}
    assert by_asset["a"]["mode"] == "reference"
    assert Path(by_asset["a"]["path"]).is_absolute()
    assert Path(by_asset["a"]["path"]).is_file()
    assert verify_delivery(bundle)["ok"] is True

    project_doc = json.loads((bundle / "project.osc.json").read_text())
    stored = {asset["id"]: asset for asset in project_doc["current"]["assets"]}
    assert Path(stored["a"]["path"]).is_absolute()
    assert Path(stored["b"]["path"]).is_absolute()

    moved = tmp_path / "moved-root"
    root.rename(moved)
    stale = verify_delivery(bundle)
    assert stale["ok"] is False
    assert {item["asset"] for item in stale["missing_media"]} >= {"a", "b", "dup"}

    dry = relink_delivery(bundle, {str(root): str(moved)}, write=False)
    assert dry["written"] is False
    assert dry["ok"] is True
    assert dry["missing"] == []
    assert dry["changed"] == []
    assert dry["project"]["assets"]
    on_disk = json.loads((bundle / "project.osc.json").read_text())
    assert {
        asset["id"]: asset["path"] for asset in on_disk["current"]["assets"]
    }["a"] == str(root / "media" / "a.bin")

    written = relink_delivery(
        bundle,
        [f"{root}={moved}"],
        write=True,
        require_online=True,
    )
    assert written["written"] is True
    assert written["ok"] is True
    assert any(item["old"].endswith("media/a.bin") for item in written["relinked"])
    relinked_manifest = json.loads((bundle / "delivery.json").read_text())
    relinked_media = {item["asset"]: item for item in relinked_manifest["media"]}
    assert relinked_media["a"]["path"] == str(moved / "media" / "a.bin")
    assert verify_delivery(bundle)["ok"] is True
    project_after = json.loads((bundle / "project.osc.json").read_text())
    paths = {asset["id"]: asset["path"] for asset in project_after["current"]["assets"]}
    assert paths["a"] == str(moved / "media" / "a.bin")
    assert paths["b"] == str(moved / "media" / "b.bin")
    resources_after = project_after["current"]["sequences"][0]
    assert Path(resources_after["styles"][0]["font_file"]) == moved / "fonts" / "test.ttf"
    assert Path(resources_after["tracks"][0]["clips"][1]["picture"]["grade"]["lut"]) == (
        moved / "luts" / "look.cube"
    )

    # Changed source fingerprints are reported and block strict relinking.
    (moved / "media" / "b.bin").write_bytes(b"changed-content")
    changed = relink_delivery(bundle, {str(root): str(moved)}, write=False)
    assert changed["ok"] is False
    assert [item["asset"] for item in changed["changed"]] == ["b"]
    with pytest.raises(ValueError, match="Relink failed"):
        relink_delivery(
            bundle,
            {str(root): str(moved)},
            write=True,
            require_online=True,
        )
    assert verify_delivery(bundle)["ok"] is False


def test_relink_can_copy_reference_sources_into_bundle(workspace, tmp_path):
    root, project = workspace
    bundle = tmp_path / "bundle"
    create_delivery(project, root, bundle, media="reference")
    moved = tmp_path / "relocated"
    root.rename(moved)
    result = relink_delivery(
        bundle,
        {str(root): str(moved)},
        write=True,
        copy=True,
        require_online=True,
    )
    assert result["ok"] is True
    assert result["copied"]
    assert {item["asset"] for item in result["copied"]} == {"a", "b", "dup"}
    manifest = json.loads((bundle / "delivery.json").read_text())
    media = {entry["asset"]: entry for entry in manifest["media"]}
    assert media["a"]["mode"] == "copy"
    assert media["a"]["path"].startswith("media/")
    assert (bundle / media["a"]["path"]).is_file()
    assert media["dup"]["path"] == media["a"]["path"]
    assert manifest["modes"]["media"] == "copy"
    project_doc = json.loads((bundle / "project.osc.json").read_text())
    paths = {asset["id"]: asset["path"] for asset in project_doc["current"]["assets"]}
    assert not Path(paths["a"]).is_absolute()
    assert (bundle / paths["a"]).is_file()
    report = verify_delivery(bundle)
    assert report["ok"] is True


def test_copied_bundle_relocates_and_detects_tampering(workspace, tmp_path):
    root, project = workspace
    bundle = tmp_path / "original"
    create_delivery(project, root, bundle, name="portable")
    moved = tmp_path / "elsewhere" / "portable"
    shutil.copytree(bundle, moved)
    shutil.rmtree(bundle)
    assert verify_delivery(moved)["ok"] is True

    # Adding an unlisted file is visible but does not hide valid files.
    extra = moved / "unexpected.txt"
    extra.write_text("extra")
    report = verify_delivery(moved)
    assert report["ok"] is False
    assert report["files"]["unexpected"] == ["unexpected.txt"]
    extra.unlink()
    assert verify_delivery(moved)["ok"] is True

    # Tampering with a copied media byte fails checksums and media match.
    manifest = json.loads((moved / "delivery.json").read_text())
    media_entry = next(item for item in manifest["media"] if item["asset"] == "a")
    media_path = moved / media_entry["path"]
    original = media_path.read_bytes()
    media_path.write_bytes(original + b"x")
    tampered = verify_delivery(moved)
    assert tampered["ok"] is False
    assert media_path.name in {
        Path(item["path"]).name for item in tampered["files"]["mismatched"]
    }
    assert any(item["path"] == media_entry["path"] for item in tampered["files"]["mismatched"])
    assert tampered["changed_media"]
    assert tampered["checksums"]["ok"] is False
    media_path.write_bytes(original)

    # Missing files are reported in checksums and files.
    (moved / "selection.json").unlink()
    missing = verify_delivery(moved)
    assert missing["ok"] is False
    assert "selection.json" in missing["files"]["missing"]
    assert any("selection.json" in item for item in missing["checksums"]["problems"])

    # Corruption inside the preview is caught by metadata verification.
    preview_path = moved / "reference.mp4"
    create_delivery(
        project,
        root,
        moved,
        name="portable",
        preview=True,
        preview_renderer=_fake_preview,
        overwrite=True,
    )
    preview_path.write_bytes(b"not-the-preview")
    preview_report = verify_delivery(moved)
    assert preview_report["ok"] is False
    assert preview_report["preview"]["match"] is False


def test_preview_and_selection_validation(workspace, tmp_path):
    root, project = workspace
    empty = Project(
        assets=(),
        sequences=(
            Sequence(
                id="main",
                tracks=(Track(id="V1", kind="video", clips=()),),
            ),
        ),
    )
    with pytest.raises(ValueError, match="preview requires"):
        create_delivery(empty, root, tmp_path / "empty-preview", preview=True)
    with pytest.raises(ValueError, match="Selection exceeds"):
        create_delivery(
            project, root, tmp_path / "bad-range", selection=FrameRange(start=0, end=99)
        )
    with pytest.raises(ValueError, match="Unknown sequence"):
        create_delivery(project, root, tmp_path / "bad-seq", sequence="missing")
    with pytest.raises(ValueError, match="media must be"):
        create_delivery(project, root, tmp_path / "bad-media", media="link")
    with pytest.raises(ValueError, match="missing_policy"):
        create_delivery(project, root, tmp_path / "bad-policy", missing_policy="skip")
    with pytest.raises(ValueError, match="Project root"):
        create_delivery(project, tmp_path / "missing-root", tmp_path / "bad-root")

    out = tmp_path / "existing"
    create_delivery(project, root, out, name="first")
    with pytest.raises(FileExistsError):
        create_delivery(project, root, out, name="second")
    replaced = create_delivery(project, root, out, name="second", overwrite=True)
    assert json.loads((out / "delivery.json").read_text())["name"] == "second"
    assert replaced["name"] == "second"

    file_out = tmp_path / "file-output"
    file_out.write_text("x")
    with pytest.raises(FileExistsError):
        create_delivery(project, root, file_out)
    created = create_delivery(project, root, out, preview=True, preview_renderer=_fake_preview, overwrite=True, selection=FrameRange(start=0, end=5))
    assert created["preview"]["window"] == {"start": 0, "end": 5}
    (out / "reference.mp4").unlink()
    report = verify_delivery(out)
    assert report["ok"] is False
    assert report["preview"]["online"] is False
    assert report["preview"]["match"] is False


def test_proxy_copy_reference_and_missing(workspace, tmp_path):
    root, project = workspace
    proxy = root / "media" / "a.proxy.mp4"
    proxy.write_bytes(b"proxy-content")
    assets = tuple(
        asset.model_copy(update={"proxy": "media/a.proxy.mp4"})
        if asset.id in ("a", "dup")
        else asset.model_copy(update={"proxy": "media/missing.proxy.mp4"})
        if asset.id == "b"
        else asset
        for asset in project.assets
    )
    with_proxies = project.model_copy(update={"assets": assets})
    (root / "media" / "b.bin").unlink()

    create_delivery(
        with_proxies,
        root,
        tmp_path / "proxy-copy",
        proxies=True,
        missing_policy="stub",
    )
    # b is missing in the workspace, so this exercises stubs + a missing proxy.
    copied_manifest = json.loads((tmp_path / "proxy-copy" / "delivery.json").read_text())
    by_asset = {item["asset"]: item for item in copied_manifest["media"]}
    assert by_asset["a"]["proxy"]["status"] == "copied"
    assert by_asset["a"]["proxy"]["path"].startswith("proxies/")
    assert (tmp_path / "proxy-copy" / by_asset["a"]["proxy"]["path"]).is_file()
    assert copied_manifest["proxies_missing"] == []
    # b was offline stub, so its proxy was never examined.
    assert by_asset["b"]["mode"] == "offline-stub"

    (root / "media" / "b.bin").write_bytes(b"beta-media-content" * 15)
    result = create_delivery(
        with_proxies,
        root,
        tmp_path / "proxy-missing",
        proxies=True,
        missing_policy="stub",
    )
    manifest = json.loads((tmp_path / "proxy-missing" / "delivery.json").read_text())
    media = {item["asset"]: item for item in manifest["media"]}
    assert media["a"]["proxy"]["status"] == "copied"
    assert media["b"]["proxy"]["status"] == "missing"
    assert manifest["proxies_missing"] == [
        {
            "asset": "b",
            "path": "media/missing.proxy.mp4",
            "resolved": str(root / "media" / "missing.proxy.mp4"),
        }
    ]
    assert any(
        (item.get("proxy") or {}).get("status") == "missing" for item in result["media"]
    )

    create_delivery(
        with_proxies,
        root,
        tmp_path / "proxy-ref",
        media="reference",
        proxies=True,
        missing_policy="stub",
        verify_sources_on_copy=False,
    )
    ref_manifest = json.loads((tmp_path / "proxy-ref" / "delivery.json").read_text())
    ref_media = {item["asset"]: item for item in ref_manifest["media"]}
    assert ref_media["a"]["proxy"]["status"] == "reference"
    assert Path(ref_media["a"]["proxy"]["path"]) == proxy.resolve()
    project_doc = json.loads((tmp_path / "proxy-ref" / "project.osc.json").read_text())
    stored = {asset["id"]: asset for asset in project_doc["current"]["assets"]}
    assert Path(stored["a"]["proxy"]).is_absolute()
    assert Path(stored["b"]["proxy"]).is_absolute()

    # Deleting the copied proxy is detected.
    proxy_bundle = tmp_path / "proxy-copy2"
    create_delivery(with_proxies, root, proxy_bundle, proxies=True, missing_policy="stub", overwrite=True)
    pm = json.loads((proxy_bundle / "delivery.json").read_text())
    p_media = {item["asset"]: item for item in pm["media"]}
    (proxy_bundle / p_media["a"]["proxy"]["path"]).unlink()
    proxy_report = verify_delivery(proxy_bundle)
    assert proxy_report["ok"] is False
    report_a = next(item for item in proxy_report["media"] if item["asset"] == "a")
    assert report_a["proxy"]["online"] is False
    assert report_a["proxy"]["match"] is False


def test_relink_project_reports_unmapped_and_relative_paths(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "clip.bin").write_bytes(b"external")
    root = tmp_path / "root"
    root.mkdir()
    project = Project(
        assets=(Asset(id="ext", path=str(external / "clip.bin"), duration=5, streams=("video",)),),
        sequences=(
            Sequence(
                id="main",
                tracks=(Track(id="V1", kind="video", clips=()),),
            ),
        ),
    )
    same, report = relink_project(project, root, [])
    assert same is project or same.assets[0].path == str(external / "clip.bin")
    assert report["ok"] is True
    assert report["unmapped"] == [
        {"asset": "ext", "path": str(external / "clip.bin"), "target": str((external / "clip.bin").resolve())}
    ]
    with pytest.raises(ValueError, match="Mappings must be"):
        relink_project(project, root, [123])
    updated, absolute = relink_project(project, root, [], relative=False)
    assert Path(updated.assets[0].path).is_absolute()


def _symlink_zip(path: Path, member: str, target: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo(member)
        info.external_attr = (0o120777 << 16)
        archive.writestr(info, target)


def test_safe_path_validation_and_archive_extraction_security(tmp_path):
    invalid = [
        "",
        "/absolute/path",
        "C:/windows/path",
        "relative\\backslash",
        "a/../b",
        "../escape",
        "a//b",
        "./a",
        "a/./b",
        "trailing/",
        "null\x00byte",
        "line\nbreak",
    ]
    for value in invalid:
        with pytest.raises(ValueError):
            safe_relative_path(value)
    assert safe_relative_path("dir/sub/file.txt").as_posix() == "dir/sub/file.txt"

    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    link = root / "link"
    link.symlink_to(outside)
    assert resolve_within(root, "safe/file.txt") == (root / "safe" / "file.txt").resolve()
    with pytest.raises(ValueError, match="escapes"):
        resolve_within(root, "link/secret.txt")
    with pytest.raises(ValueError):
        resolve_within(root, "../outside/secret.txt")

    # Traversal member inside zip.
    traversal_zip = tmp_path / "traversal.zip"
    with zipfile.ZipFile(traversal_zip, "w") as archive:
        archive.writestr("../evil.txt", "bad")
    with pytest.raises(ValueError):
        extract_archive(traversal_zip, tmp_path / "out-traversal")
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "out-traversal").joinpath("..", "evil.txt").exists()

    # Symlink member inside zip.
    symlink_zip = tmp_path / "symlink.zip"
    _symlink_zip(symlink_zip, "link", "/etc/passwd")
    with pytest.raises(ValueError, match="symbolic link"):
        extract_archive(symlink_zip, tmp_path / "out-symlink")

    # Duplicate normalized members.
    duplicate_zip = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(duplicate_zip, "w") as archive:
        archive.writestr("a.txt", "one")
        archive.writestr("a.txt", "two")
    with pytest.raises(ValueError, match="Duplicate archive member"):
        extract_archive(duplicate_zip, tmp_path / "out-duplicate")

    # Tar traversal, symlink, hardlink and FIFO entries.
    tar_traversal = tmp_path / "tar-traversal.tar"
    with tarfile.open(tar_traversal, "w") as archive:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"bad"))
    with pytest.raises(ValueError):
        extract_archive(tar_traversal, tmp_path / "out-tar-traversal")

    tar_symlink = tmp_path / "tar-symlink.tar"
    with tarfile.open(tar_symlink, "w") as archive:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    with pytest.raises(ValueError, match="link"):
        extract_archive(tar_symlink, tmp_path / "out-tar-symlink")

    tar_hardlink = tmp_path / "tar-hardlink.tar"
    with tarfile.open(tar_hardlink, "w") as archive:
        info = tarfile.TarInfo("hard")
        info.type = tarfile.LNKTYPE
        info.linkname = "target"
        archive.addfile(info)
    with pytest.raises(ValueError, match="link"):
        extract_archive(tar_hardlink, tmp_path / "out-tar-hard")

    tar_fifo = tmp_path / "tar-fifo.tar"
    with tarfile.open(tar_fifo, "w") as archive:
        info = tarfile.TarInfo("fifo")
        info.type = tarfile.FIFOTYPE
        archive.addfile(info)
    with pytest.raises(ValueError, match="Unsupported archive member"):
        extract_archive(tar_fifo, tmp_path / "out-tar-fifo")

    # Destination and archive errors.
    valid = tmp_path / "valid.zip"
    write_archive({"a.txt": b"a"}, valid, archive_format="zip")
    destination = tmp_path / "dest"
    destination.mkdir()
    (destination / "keep.txt").write_text("keep")
    with pytest.raises(FileExistsError):
        extract_archive(valid, destination)
    assert extract_archive(valid, destination, overwrite=True)["count"] == 1
    target_file = tmp_path / "dest-file"
    target_file.write_text("x")
    with pytest.raises(IsADirectoryError):
        extract_archive(valid, target_file)
    with pytest.raises(FileNotFoundError):
        extract_archive(tmp_path / "missing.zip", tmp_path / "out-missing")
    unknown = tmp_path / "unknown.bin"
    unknown.write_bytes(b"not an archive")
    with pytest.raises(ValueError, match="Unsupported archive format"):
        extract_archive(unknown, tmp_path / "out-unknown")
    with pytest.raises(ValueError, match="exceeds"):
        extract_archive(valid, tmp_path / "out-limit", max_files=0)
    with pytest.raises(ValueError, match="exceeds"):
        extract_archive(valid, tmp_path / "out-bytes", max_bytes=0)
    with pytest.raises(ValueError, match="Archive format"):
        write_archive({"a.txt": b"a"}, tmp_path / "bad.zip", archive_format="rar")
    existing = tmp_path / "exists.zip"
    existing.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        write_archive({"a.txt": b"a"}, existing, archive_format="zip")
    directory = tmp_path / "dir.zip"
    directory.mkdir()
    with pytest.raises(IsADirectoryError):
        write_archive({"a.txt": b"a"}, directory, archive_format="zip", overwrite=True)


def test_cli_helpers_create_verify_relink_extract(workspace, tmp_path):
    root, project = workspace
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    add_commands(commands)

    class FakeStore:
        def __init__(self, p):
            self._project = p
            self.path = root / "project.osc.json"

        def load(self):
            return self._project

    store = FakeStore(project)
    out = tmp_path / "cli-bundle"
    args = parser.parse_args(["delivery", "create", str(out), "--name", "cli"])
    created = execute(store, args)
    assert created["name"] == "cli"
    assert created["sequence"] == "main"

    verify_args = parser.parse_args(["delivery", "verify", str(out)])
    assert execute(store, verify_args)["ok"] is True

    archive = tmp_path / "cli-bundle.zip"
    archive_args = parser.parse_args(
        ["delivery", "create", str(archive), "--archive", "zip", "--name", "cli-zip"]
    )
    assert execute(store, archive_args)["bundle_format"] == "zip"

    extract_dir = tmp_path / "cli-extracted"
    extract_args = parser.parse_args(
        ["delivery", "extract", str(archive), str(extract_dir)]
    )
    assert execute(store, extract_args)["count"] > 0
    assert verify_delivery(extract_dir)["ok"] is True

    relink_args = parser.parse_args(
        ["delivery", "relink", str(out), "--map", f"{root}={root}", "--no-write"]
    )
    relinked = execute(store, relink_args)
    assert relinked["written"] is False
    assert relinked["ok"] is True

    moved = tmp_path / "cli-moved"
    root.rename(moved)
    write_args = parser.parse_args(
        [
            "delivery",
            "relink",
            str(out),
            "--map",
            f"{root}={moved}",
            "--absolute",
            "--require-online",
        ]
    )
    written = execute(store, write_args)
    assert written["written"] is True
    assert verify_delivery(out)["ok"] is True

    parser2 = argparse.ArgumentParser()
    commands2 = parser2.add_subparsers(dest="command", required=True)
    add_commands(commands2)
    empty_parser = argparse.Namespace(delivery_action="unknown")
    with pytest.raises(ValueError, match="Unknown delivery action"):
        execute(store, empty_parser)
