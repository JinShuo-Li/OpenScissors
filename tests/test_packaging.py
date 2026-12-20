"""Tests for deterministic release packaging, launchers and verification."""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from openscissors import packaging

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_PACKAGE = REPO_ROOT / "src" / "openscissors"
VERSION = "1.2.3"
PLATFORM = "linux-x86_64"


def _synthetic_package(base: Path) -> Path:
    """Create a minimal package tree that satisfies the completeness check."""
    if base.exists():
        shutil.rmtree(base)
    package = base / "src" / "openscissors"
    package.mkdir(parents=True)
    for name in packaging.REQUIRED_CORE_FILES:
        (package / name).write_text("# stub for packaging tests\n", encoding="utf8")
    html = "<!DOCTYPE html><html><head><title>Stub</title></head><body>" + "x" * 120 + "</body></html>"
    for name in packaging.REQUIRED_HTML:
        (package / name).write_text(html, encoding="utf8")
    brands = package / "brands"
    brands.mkdir()
    for brand in packaging.REQUIRED_BRAND_IDS:
        (brands / f"{brand}.json").write_text(
            json.dumps(
                {
                    "id": brand,
                    "name": brand.title(),
                    "format": "json",
                    "tokens": {"background": "#000000"},
                }
            ),
            encoding="utf8",
        )
    skills = package / "skills"
    skills.mkdir()
    for index in range(packaging.DEFAULT_SKILL_COUNT):
        (skills / f"skill-{index:02d}.md").write_text(f"# Skill {index}\n", encoding="utf8")
    packages = package / "packages"
    for index in range(packaging.DEFAULT_PACKAGE_COUNT):
        directory = packages / f"group-{index % 6}" / f"component-{index:02d}"
        (directory / "presets").mkdir(parents=True)
        (directory / "examples").mkdir()
        (directory / "component.toml").write_text(
            f'id = "component-{index:02d}"\n', encoding="utf8"
        )
        (directory / "params.py").write_text("PARAMS = {}\n", encoding="utf8")
        (directory / "build.py").write_text("# never executed while packaging\n", encoding="utf8")
        (directory / "SKILL.md").write_text(f"# Component {index}\n", encoding="utf8")
        (directory / "presets" / "default.json").write_text(
            '{"id": "default"}\n', encoding="utf8"
        )
        (directory / "examples" / "example.json").write_text(
            '{"id": "example"}\n', encoding="utf8"
        )
    starter = package / "starter"
    starter.mkdir()
    (starter / "package.json").write_text(
        '{"name": "openscissors-starter", "private": true}\n', encoding="utf8"
    )
    (starter / "index.tsx").write_text("export const starter = true;\n", encoding="utf8")
    (starter / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true}}\n', encoding="utf8"
    )
    for name in packaging.REQUIRED_PACKAGE_ASSETS:
        target = package / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "{}" if name.endswith(".json") else "export {};\n", encoding="utf8"
        )
    return package


def _artifact(release: dict, kind: str) -> Path:
    for item in release["artifacts"]:
        if item["format"] == kind:
            return Path(item["path"])
    raise AssertionError(f"Artifact {kind!r} not found in {release['artifacts']!r}")


def _file_tree(root: Path) -> dict[str, tuple[bytes, int]]:
    tree = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            tree[relative] = (path.read_bytes(), path.stat().st_mode & 0o777)
    return tree


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def release(tmp_path_factory) -> dict:
    output = tmp_path_factory.mktemp("release-output")
    return packaging.build_release(
        output,
        PLATFORM,
        formats=("dir", "zip", "tar", "tar.gz"),
        wheel=True,
        version=VERSION,
        target_verified=True,
    )


def test_completeness_real_package_and_source_resolution():
    report = packaging.check_completeness()
    assert report["format"] == packaging.COMPLETENESS_FORMAT
    assert report["ok"] is True, report["problems"]
    assert report["problems"] == []
    assert report["counts"] == {
        "brands": 4,
        "skills": 22,
        "packages": 48,
        "starter": 3,
        "html": 3,
        "core_files": len(packaging.REQUIRED_CORE_FILES),
        "assets": len(packaging.REQUIRED_PACKAGE_ASSETS),
    }
    details = report["details"]
    assert Path(details["package_root"]) == REPO_PACKAGE
    assert details["brands"]["ids"] == sorted(packaging.REQUIRED_BRAND_IDS)
    assert details["html"]["viewer.html"]["bytes"] > 100
    assert set(details["starter"]["files"]) == set(packaging.REQUIRED_STARTER_FILES)
    assert all(entry["missing"] == [] for entry in details["packages"]["entries"])
    assert set(report["details"]["core_files"]) == set(packaging.REQUIRED_CORE_FILES)
    from_root = packaging.check_completeness(REPO_ROOT)
    from_src = packaging.check_completeness(REPO_ROOT / "src")
    from_package = packaging.check_completeness(REPO_PACKAGE)
    for other in (from_root, from_src, from_package):
        assert other["ok"] is True
        assert Path(other["details"]["package_root"]) == REPO_PACKAGE
    with pytest.raises(ValueError, match="openscissors package tree"):
        packaging.check_completeness(REPO_PACKAGE / "brands")


def test_completeness_synthetic_missing_core_and_html(tmp_path):
    package = _synthetic_package(tmp_path / "base")
    assert packaging.check_completeness(package)["ok"] is True
    assert packaging.check_completeness(tmp_path / "base")["ok"] is True

    (package / "server.py").unlink()
    report = packaging.check_completeness(package)
    assert report["ok"] is False
    assert any("Missing core package files: server.py" in p for p in report["problems"])

    (package / "viewer.html").unlink()
    (package / "compare.html").write_text("tiny", encoding="utf8")
    report = packaging.check_completeness(package)
    problems = " | ".join(report["problems"])
    assert "Missing HTML asset: viewer.html" in problems
    assert "HTML asset is not a document: compare.html" in problems
    assert "HTML asset is unexpectedly small: compare.html" in problems


def test_completeness_synthetic_brands_skills_packages_and_starter(tmp_path):
    package = _synthetic_package(tmp_path / "base")
    brands = package / "brands"
    (brands / "academic.json").unlink()
    (brands / "broadcast.json").write_text("{not json", encoding="utf8")
    (brands / "cinematic.json").write_text("[]", encoding="utf8")
    editorial = json.loads((brands / "editorial.json").read_text(encoding="utf8"))
    editorial.pop("format")
    (brands / "editorial.json").write_text(json.dumps(editorial), encoding="utf8")
    skills = package / "skills"
    (skills / "skill-00.md").write_text("", encoding="utf8")
    (skills / "skill-01.md").unlink()
    component = package / "packages" / "group-0" / "component-00"
    (component / "component.toml").unlink()
    (component / "presets" / "default.json").write_text("{bad", encoding="utf8")
    (component / "examples" / "example.json").write_text("[]", encoding="utf8")
    (package / "starter" / "index.tsx").unlink()
    (package / "starter" / "package.json").write_text("{", encoding="utf8")

    report = packaging.check_completeness(package)
    assert report["ok"] is False
    problems = " | ".join(report["problems"])
    assert "Expected at least 4 brand packs, found 3" in problems
    assert "Invalid brand JSON: broadcast.json" in problems
    assert "Brand file must contain an object: cinematic.json" in problems
    assert "Brand editorial.json is missing field: format" in problems
    assert "Missing required brands: academic" in problems
    assert "Empty skill document: skill-00.md" in problems
    assert "Expected at least 14 skill documents, found 13" in problems
    assert "Invalid package JSON group-0/component-00/default.json" in problems
    assert "Package JSON must be an object: group-0/component-00/example.json" in problems
    assert "Package group-0/component-00 is incomplete: missing component.toml" in problems
    assert "Missing starter file: index.tsx" in problems
    assert "Invalid starter package.json" in problems


def test_completeness_strict_raises_and_counts_missing_packages(tmp_path):
    package = _synthetic_package(tmp_path / "strict")
    for index in range(2):
        shutil.rmtree(package / "packages" / f"group-{index}" / f"component-{index:02d}")
    with pytest.raises(ValueError, match="Package data completeness check failed"):
        packaging.check_completeness(package, strict=True)
    report = packaging.check_completeness(package)
    assert report["counts"]["packages"] == 46
    assert any(
        "Expected at least 48 component packages, found 46" in p
        for p in report["problems"]
    )


def test_release_directory_layout_metadata_and_checksums(release):
    output = Path(release["output"])
    assert Path(release["index"]) == output / "release-index.json"
    assert [item["format"] for item in release["artifacts"]] == [
        "dir",
        "zip",
        "tar",
        "tar.gz",
        "whl",
    ]
    index = json.loads(Path(release["index"]).read_text(encoding="utf8"))
    assert index["format"] == "openscissors.release-index/1"
    assert index["name"] == "openscissors"
    assert index["version"] == VERSION
    assert index["platform"] == PLATFORM
    assert index["completeness"]["ok"] is True
    assert index["completeness"]["counts"]["packages"] == 48
    assert len(index["artifacts"]) == 5
    for item in release["artifacts"]:
        path = Path(item["path"])
        assert path.exists()
        indexed = next(entry for entry in index["artifacts"] if entry["format"] == item["format"])
        assert indexed["path"] == str(path)
        assert indexed["sha256"] == item["sha256"]
        assert indexed["bytes"] == item["bytes"]
        if item["format"] != "dir":
            assert _sha256(path.read_bytes()) == item["sha256"]

    bundle = _artifact(release, "dir")
    assert bundle == output / f"openscissors-{VERSION}-{PLATFORM}"
    release_data = json.loads((bundle / "release.json").read_text(encoding="utf8"))
    assert release_data["format"] == packaging.RELEASE_FORMAT
    assert release_data["name"] == "openscissors"
    assert release_data["version"] == VERSION
    assert release_data["platform"] == PLATFORM
    assert release_data["python_requires"] == ">=3.11"
    assert release_data["pure_python"] is True
    assert release_data["wheel_tag"] == "py3-none-any"
    assert release_data["target_verified"] is True
    assert release_data["build_tool"] == "stdlib"
    assert "Linux/WSL" in release_data["cross_platform_note"]
    assert "macOS" in release_data["cross_platform_note"]
    assert "Windows" in release_data["cross_platform_note"]
    assert release_data["launchers"] == {
        "posix": packaging.LAUNCHER_POSIX_NAME,
        "windows": packaging.LAUNCHER_WINDOWS_NAME,
    }

    tree = _file_tree(bundle)
    assert set(tree) == set(release_data["files"]) | {"release.json", "checksums.sha256"}
    for relative, entry in release_data["files"].items():
        data = tree[relative][0]
        assert entry == {"bytes": len(data), "sha256": _sha256(data)}
    assert not any(
        part in packaging.EXCLUDED_DIRS or part.startswith(".")
        for relative in tree
        for part in relative.split("/")[:-1]
    )
    assert not any(relative.endswith(".pyc") for relative in tree)
    assert "openscissors/__pycache__" not in " ".join(tree)
    assert "openscissors/viewer.html" in tree
    assert "openscissors/compare.html" in tree
    assert "openscissors/brands/academic.json" in tree
    assert "openscissors/starter/index.tsx" in tree
    assert "openscissors/delivery.py" in tree
    assert "openscissors/packaging.py" in tree
    assert "openscissors/packages" in " ".join(tree)

    checksum_lines = (bundle / "checksums.sha256").read_text(encoding="utf8").splitlines()
    checksum_entries = {}
    for line in checksum_lines:
        digest, relative = line.split("  ", 1)
        assert relative not in checksum_entries
        checksum_entries[relative] = digest
    assert set(checksum_entries) == set(tree) - {"checksums.sha256"}
    for relative, digest in checksum_entries.items():
        assert _sha256(tree[relative][0]) == digest

    launcher = bundle / packaging.LAUNCHER_POSIX_NAME
    if os.name == "posix":
        assert stat.S_IMODE(launcher.stat().st_mode) == 0o755
    launcher_text = launcher.read_text(encoding="utf8")
    assert launcher_text.startswith("#!/bin/sh\n")
    assert "OPENSCISSORS_PYTHON" in launcher_text
    assert 'exec "$PYTHON_BIN" -m openscissors "$@"' in launcher_text
    windows = bundle / packaging.LAUNCHER_WINDOWS_NAME
    if os.name == "posix":
        assert stat.S_IMODE(windows.stat().st_mode) == 0o644
    windows_bytes = windows.read_bytes()
    assert b"\r\n" in windows_bytes
    windows_text = windows_bytes.decode("utf8")
    assert "OPENSCISSORS_PYTHON" in windows_text
    assert "PYTHONPATH" in windows_text
    assert "-m openscissors %*" in windows_text
    assert "exit /b %ERRORLEVEL%" in windows_text

    report = packaging.verify_release(bundle, smoke=True, platform=PLATFORM)
    assert report["ok"] is True, report["errors"]
    assert report["kind"] == "dir"
    assert report["root"] == str(bundle.resolve())
    assert report["version"] == VERSION
    assert report["platform"] == PLATFORM
    assert report["checksums"]["ok"] is True
    assert report["checksums"]["listed"] == len(tree) - 1
    assert report["wheel"] is None
    assert report["completeness"]["ok"] is True
    assert report["errors"] == []
    smoke = report["smoke"]
    assert smoke["ok"] is True
    assert smoke["import"]["ok"] is True
    assert smoke["import"]["inside_bundle"] is True
    assert smoke["import"]["modules"] == [
        "delivery",
        "interchange",
        "workers",
        "player",
        "packaging",
        "live",
        "collab",
        "color_management",
        "scene.schema",
        "scene.remotion",
        "scoring.cli",
        "scoring.render",
    ]
    assert smoke["cli_schema"]["ok"] is True
    assert "$defs" in smoke["cli_schema"]["keys"]
    assert "items" in smoke["cli_schema"]["keys"]
    if os.name == "posix":
        assert smoke["launcher"]["attempted"] is True
        assert smoke["launcher"]["ok"] is True
        assert smoke["launcher"]["returncode"] == 0
    else:
        assert smoke["launcher"]["attempted"] is False
        assert smoke["launcher"]["skipped_reason"] == "not running on POSIX"
    assert smoke["windows_launcher"]["present"] is True
    assert smoke["windows_launcher"]["content_ok"] is True
    assert not (bundle / "openscissors" / "__pycache__").exists()
    assert packaging.verify_release(bundle, smoke=True, platform=PLATFORM)["ok"]


def test_release_archives_are_deterministic_and_verified(release, tmp_path):
    base = f"openscissors-{VERSION}-{PLATFORM}"
    tar_path = _artifact(release, "tar")
    tgz_path = _artifact(release, "tar.gz")
    zip_path = _artifact(release, "zip")

    for kind, path in (("zip", zip_path), ("tar", tar_path), ("tar.gz", tgz_path)):
        report = packaging.verify_release(path, smoke=True, platform=PLATFORM)
        assert report["ok"] is True, (kind, report["errors"])
        assert report["kind"] == "archive"
        assert report["root"] is None
        assert report["version"] == VERSION
        assert report["platform"] == PLATFORM
        assert report["checksums"]["ok"] is True
        assert report["completeness"]["ok"] is True
        assert report["smoke"]["ok"] is True
        if os.name == "posix":
            assert report["smoke"]["launcher"]["ok"] is True
        else:
            assert report["smoke"]["launcher"]["attempted"] is False
        assert report["smoke"]["import"]["inside_bundle"] is True

    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        assert archive.testzip() is None
        assert infos
        names = [info.filename for info in infos]
        assert names == sorted(names)
        assert all(name.startswith(f"{base}/") for name in names)
        assert all(not info.is_dir() for info in infos)
        assert all(info.date_time == packaging.FIXED_ZIP_TIME for info in infos)
        assert all(info.create_system == 3 for info in infos)
        assert all(info.compress_type == zipfile.ZIP_DEFLATED for info in infos)
        for info in infos:
            relative = info.filename[len(base) + 1 :]
            expected_mode = 0o755 if relative == packaging.LAUNCHER_POSIX_NAME else 0o644
            assert ((info.external_attr >> 16) & 0o777) == expected_mode
            assert info.filename not in ("../escape.txt", "/escape.txt")
        assert f"{base}/release.json" in names
        assert f"{base}/bin/openscissors" in names
        assert f"{base}/openscissors/packaging.py" in names

    tar_bytes = tar_path.read_bytes()
    with tarfile.open(tar_path, "r:") as archive:
        members = archive.getmembers()
    assert members
    assert members[0].isdir()
    assert members[0].name.rstrip("/") == base
    tar_files = {}
    for member in members[1:]:
        assert member.isfile(), member.name
        assert member.name.startswith(f"{base}/")
        assert member.mtime == 0
        assert member.uid == 0
        assert member.gid == 0
        assert member.uname == ""
        assert member.gname == ""
        relative = member.name[len(base) + 1 :]
        expected_mode = 0o755 if relative == packaging.LAUNCHER_POSIX_NAME else 0o644
        assert member.mode == expected_mode
        tar_files[relative] = member.size
    assert "release.json" in tar_files
    assert "bin/openscissors.cmd" in tar_files
    assert "openscissors/viewer.html" in tar_files

    gz_bytes = tgz_path.read_bytes()
    assert gz_bytes[:2] == b"\x1f\x8b"
    assert gz_bytes[3] & 0x08 == 0
    assert gz_bytes[4:8] == b"\x00\x00\x00\x00"
    assert gzip.decompress(gz_bytes) == tar_bytes

    snapshot_package = tmp_path / "snapshot" / "src" / "openscissors"
    shutil.copytree(
        REPO_PACKAGE,
        snapshot_package,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )
    first_build = packaging.build_release(
        tmp_path / "snapshot-build-a",
        PLATFORM,
        formats=("dir", "zip", "tar", "tar.gz"),
        wheel=True,
        source=snapshot_package,
        version=VERSION,
        target_verified=True,
    )
    second_build = packaging.build_release(
        tmp_path / "snapshot-build-b",
        PLATFORM,
        formats=("dir", "zip", "tar", "tar.gz"),
        wheel=True,
        source=snapshot_package,
        version=VERSION,
        target_verified=True,
    )
    for kind in ("zip", "tar", "tar.gz", "whl"):
        first = _artifact(first_build, kind)
        again = _artifact(second_build, kind)
        assert first.read_bytes() == again.read_bytes()
        assert _sha256(first.read_bytes()) == _sha256(again.read_bytes())
    assert _file_tree(_artifact(first_build, "dir")) == _file_tree(
        _artifact(second_build, "dir")
    )

    alias = tmp_path / "alias.tgz"
    alias_result = packaging.create_release_bundle(
        alias,
        PLATFORM,
        format="tgz",
        source=snapshot_package,
        version=VERSION,
        target_verified=True,
        completeness_strict=True,
    )
    snapshot_tgz = _artifact(second_build, "tar.gz")
    assert alias_result["format"] == "tgz"
    assert alias_result["sha256"] == _sha256(snapshot_tgz.read_bytes())
    assert alias.read_bytes() == snapshot_tgz.read_bytes()


def test_wheel_structure_metadata_record_and_verification(release, tmp_path):
    wheel = _artifact(release, "whl")
    assert wheel.name == f"openscissors-{VERSION}-py3-none-any.whl"
    report = packaging.verify_release(wheel, smoke=True)
    assert report["ok"] is True, report["errors"]
    assert report["kind"] == "whl"
    assert report["root"] is None
    assert report["version"] == VERSION
    assert report["platform"] == "any"
    assert report["checksums"] is None
    wheel_report = report["wheel"]
    assert wheel_report["ok"] is True
    assert wheel_report["dist_info"] == f"openscissors-{VERSION}.dist-info"
    assert wheel_report["tags"] == ["py3-none-any"]
    assert wheel_report["metadata_name"] == "openscissors"
    assert wheel_report["metadata_version"] == VERSION
    assert wheel_report["missing"] == []
    assert wheel_report["mismatched"] == []
    assert wheel_report["unlisted"] == []
    assert report["completeness"]["ok"] is True
    smoke = report["smoke"]
    assert smoke["ok"] is True
    assert smoke["import"]["ok"] is True
    assert smoke["import"]["inside_bundle"] is True
    assert smoke["cli_schema"]["ok"] is True
    assert smoke["launcher"]["attempted"] is False
    assert smoke["launcher"]["skipped_reason"] == "POSIX launcher not present in this bundle"
    assert smoke["windows_launcher"]["present"] is False

    dist_info = f"openscissors-{VERSION}.dist-info"
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert archive.testzip() is None
        assert not any(name.startswith("/") or ".." in name.split("/") for name in names)
        assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)
        assert not any(name.endswith("/release.json") for name in names)
        assert not any(name.startswith("bin/") for name in names)
        assert f"{dist_info}/METADATA" in names
        assert f"{dist_info}/WHEEL" in names
        assert f"{dist_info}/RECORD" in names
        assert f"{dist_info}/entry_points.txt" in names
        assert "openscissors/packaging.py" in names
        assert "openscissors/delivery.py" in names
        assert "openscissors/interchange.py" in names
        assert "openscissors/workers.py" in names
        assert "openscissors/player.py" in names
        assert "openscissors/viewer.html" in names
        assert "openscissors/brands/academic.json" in names
        assert "openscissors/starter/package.json" in names
        package_data = [name for name in names if name.startswith("openscissors/packages/")]
        components = {"/".join(name.split("/")[:4]) for name in package_data}
        assert len(components) == 48
        assert "openscissors/packages/rhythm/action_match/component.toml" in names

        metadata = archive.read(f"{dist_info}/METADATA").decode("utf8").splitlines()
        assert "Metadata-Version: 2.1" in metadata
        assert "Name: openscissors" in metadata
        assert f"Version: {VERSION}" in metadata
        assert "Requires-Python: >=3.11" in metadata
        assert any(line.startswith("Summary: ") for line in metadata)
        project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf8"))[
            "project"
        ]
        for dependency in project["dependencies"]:
            assert f"Requires-Dist: {dependency}" in metadata
        assert "Provides-Extra: dev" in metadata
        assert 'Requires-Dist: pytest>=8; extra == "dev"' in metadata
        assert 'Requires-Dist: ruff>=0.11; extra == "dev"' in metadata

        wheel_text = archive.read(f"{dist_info}/WHEEL").decode("utf8").splitlines()
        assert "Wheel-Version: 1.0" in wheel_text
        assert "Root-Is-Purelib: true" in wheel_text
        assert "Tag: py3-none-any" in wheel_text
        assert any(line.startswith("Generator: ") for line in wheel_text)
        assert (
            archive.read(f"{dist_info}/entry_points.txt").decode("utf8")
            == "[console_scripts]\nopenscissors = openscissors.cli:main\n"
        )
        assert archive.read(f"{dist_info}/top_level.txt") == b"openscissors\n"

        record_path = f"{dist_info}/RECORD"
        rows = list(
            csv.reader(io.StringIO(archive.read(record_path).decode("utf8")))
        )
        assert all(len(row) == 3 for row in rows)
        by_name = {row[0]: (row[1], row[2]) for row in rows}
        assert set(by_name) == set(names)
        assert by_name[record_path] == ("", "")
        for name in names:
            if name == record_path:
                continue
            digest, size = by_name[name]
            data = archive.read(name)
            assert digest.startswith("sha256=")
            encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
            assert digest.split("=", 1)[1] == encoded.decode("ascii")
            assert int(size) == len(data)

    output_dir = tmp_path / "wheel-out"
    output_dir.mkdir()
    built = packaging.build_wheel(output_dir, version=VERSION)
    assert built["output"] == str(output_dir / wheel.name)
    assert _sha256(Path(built["output"]).read_bytes()) == built["sha256"]
    assert built["method"] == "stdlib"
    assert built["format"] == "whl"
    assert built["platform"] == "any"
    assert built["wheel_tag"] == "py3-none-any"
    assert f"{dist_info}/RECORD,," in built["record"]
    assert packaging.verify_release(built["output"], smoke=False)["ok"] is True
    assert built["release"]["target_verified"] is False
    with pytest.raises(FileExistsError):
        packaging.build_wheel(output_dir, version=VERSION)
    again = packaging.build_wheel(output_dir, version=VERSION, overwrite=True)
    assert again["sha256"] == built["sha256"]

    explicit = tmp_path / "explicit.whl"
    explicit_result = packaging.build_wheel(explicit, version=VERSION)
    assert explicit_result["output"] == str(explicit)
    assert zipfile.is_zipfile(explicit)
    with pytest.raises(ValueError, match="Unknown wheel build method"):
        packaging.build_wheel(tmp_path / "bad.whl", version=VERSION, method="other")


def test_wheel_external_method_fallback_and_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(
        packaging,
        "optional_tooling",
        lambda: {"python_build": False, "fallback": "stdlib"},
    )
    missing = tmp_path / "fallback.whl"
    with pytest.raises(RuntimeError, match="stdlib"):
        packaging.build_wheel(missing, version=VERSION, method="external")
    assert not missing.exists()

    monkeypatch.setattr(
        packaging,
        "optional_tooling",
        lambda: {"python_build": True, "fallback": "stdlib"},
    )

    def failing_run(command, **kwargs):
        assert command[1:3] == ["-m", "build"]
        return subprocess.CompletedProcess(command, 1, "", "wheel build exploded")

    monkeypatch.setattr(packaging.subprocess, "run", failing_run)
    failed = tmp_path / "failed.whl"
    with pytest.raises(RuntimeError, match="External wheel build failed") as excinfo:
        packaging.build_wheel(failed, version=VERSION, method="external")
    assert "wheel build exploded" in str(excinfo.value)
    assert not failed.exists()

    monkeypatch.setattr(
        packaging.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    empty = tmp_path / "empty.whl"
    with pytest.raises(RuntimeError, match="produced no wheel"):
        packaging.build_wheel(empty, version=VERSION, method="external")


def test_create_release_bundle_options_and_validation(tmp_path):
    target = tmp_path / "no-launchers"
    result = packaging.create_release_bundle(
        target,
        PLATFORM,
        format="dir",
        version=VERSION,
        include_launchers=False,
    )
    assert result["ok"] is True
    assert result["release"]["launchers"] == {"posix": None, "windows": None}
    assert result["release"]["target_verified"] is False
    assert not (target / "bin").exists()
    report = packaging.verify_release(target, smoke=True)
    assert report["ok"] is True, report["errors"]
    assert report["smoke"]["launcher"]["attempted"] is False
    assert (
        report["smoke"]["launcher"]["skipped_reason"]
        == "POSIX launcher not present in this bundle"
    )
    assert report["smoke"]["windows_launcher"]["present"] is False

    (target / "junk.txt").write_text("junk", encoding="utf8")
    with pytest.raises(FileExistsError):
        packaging.create_release_bundle(
            target,
            PLATFORM,
            format="dir",
            version=VERSION,
            include_launchers=False,
        )
    assert (target / "junk.txt").exists()
    replaced = packaging.create_release_bundle(
        target,
        PLATFORM,
        format="dir",
        version=VERSION,
        include_launchers=False,
        overwrite=True,
    )
    assert replaced["ok"] is True
    assert not (target / "junk.txt").exists()

    conflicting = tmp_path / "conflicting.zip"
    conflicting.write_text("not a bundle", encoding="utf8")
    with pytest.raises(FileExistsError, match="Output is a file"):
        packaging.create_release_bundle(
            conflicting, PLATFORM, format="dir", version=VERSION, overwrite=True
        )
    with pytest.raises(FileExistsError):
        packaging.create_release_bundle(
            conflicting, PLATFORM, format="zip", version=VERSION, overwrite=False
        )
    zipped = packaging.create_release_bundle(
        conflicting, PLATFORM, format="zip", version=VERSION, overwrite=True
    )
    assert zipped["ok"] is True
    assert zipfile.is_zipfile(conflicting)
    report = packaging.verify_release(conflicting, smoke=False)
    assert report["ok"] is True, report["errors"]

    with pytest.raises(ValueError, match="format must be one of"):
        packaging.create_release_bundle(
            tmp_path / "invalid-format", PLATFORM, format="rar", version=VERSION
        )
    assert not (tmp_path / "invalid-format").exists()
    for platform in ("", "bad/platform", "-bad", "a" * 65, "has space"):
        with pytest.raises(ValueError, match="Platform tag"):
            packaging.create_release_bundle(
                tmp_path / "invalid-platform", platform, format="dir", version=VERSION
            )
    for version in ("bad version", "../evil", "v1.2.3"):
        with pytest.raises(ValueError, match="Invalid package version"):
            packaging.create_release_bundle(
                tmp_path / "invalid-version", PLATFORM, format="dir", version=version
            )

    mac_package = _synthetic_package(tmp_path / "mac-package")
    mac_target = tmp_path / "macos-bundle"
    mac = packaging.create_release_bundle(
        mac_target,
        "macos-arm64",
        format="dir",
        source=mac_package,
        version=VERSION,
    )
    assert mac["ok"] is True
    assert mac["platform"] == "macos-arm64"
    assert mac["release"]["platform"] == "macos-arm64"
    assert mac["completeness"]["ok"] is True
    assert packaging.verify_release(mac_target, smoke=False, platform="macos-arm64")["ok"]


def test_completeness_strict_false_release_is_flagged_by_verify(tmp_path):
    package = _synthetic_package(tmp_path / "incomplete-package")
    (package / "viewer.html").unlink()
    assert packaging.check_completeness(package)["ok"] is False
    target = tmp_path / "incomplete-dir"
    result = packaging.create_release_bundle(
        target,
        PLATFORM,
        format="dir",
        source=package,
        version=VERSION,
        completeness_strict=False,
    )
    assert result["ok"] is True
    assert result["completeness"]["ok"] is False
    assert any(
        "Missing HTML asset: viewer.html" in problem
        for problem in result["completeness"]["problems"]
    )
    report = packaging.verify_release(target, smoke=False)
    assert report["ok"] is False
    assert report["checksums"]["ok"] is True
    assert report["errors"] == ["Package data completeness check failed"]

    wheel_path = tmp_path / "incomplete.whl"
    wheel = packaging.create_release_bundle(
        wheel_path,
        PLATFORM,
        format="whl",
        source=package,
        version=VERSION,
        completeness_strict=False,
    )
    assert wheel["ok"] is True
    assert wheel["completeness"]["ok"] is False
    wheel_report = packaging.verify_release(wheel_path, smoke=False)
    assert wheel_report["ok"] is False
    assert wheel_report["wheel"]["ok"] is True
    assert wheel_report["errors"] == ["Package data completeness check failed"]


def test_build_release_subsets_overwrite_and_index(tmp_path):
    output = tmp_path / "subset-release"
    result = packaging.build_release(
        output,
        "windows-x86_64",
        formats=("zip", "tgz", "zip"),
        wheel=False,
        version="2.0.0",
    )
    assert [item["format"] for item in result["artifacts"]] == ["zip", "tar.gz"]
    assert result["wheel"] is None
    assert Path(result["index"]).is_file()
    index = json.loads(Path(result["index"]).read_text(encoding="utf8"))
    assert index["format"] == "openscissors.release-index/1"
    assert index["name"] == "openscissors"
    assert index["version"] == "2.0.0"
    assert index["platform"] == "windows-x86_64"
    assert [item["format"] for item in index["artifacts"]] == ["zip", "tar.gz"]
    for item in result["artifacts"]:
        path = Path(item["path"])
        assert path.is_file()
        assert path.stat().st_size == item["bytes"]
        assert _sha256(path.read_bytes()) == item["sha256"]
        assert index["artifacts"][[a["format"] for a in result["artifacts"]].index(
            item["format"]
        )]["sha256"] == item["sha256"]
    assert packaging.verify_release(
        Path(result["artifacts"][0]["path"]),
        smoke=False,
        platform="windows-x86_64",
    )["ok"]

    original_hashes = {item["format"]: item["sha256"] for item in result["artifacts"]}
    zip_path = Path(result["artifacts"][0]["path"])
    zip_path.write_bytes(b"tampered")
    with pytest.raises(FileExistsError):
        packaging.build_release(
            output,
            "windows-x86_64",
            formats=("zip", "tar.gz"),
            wheel=False,
            version="2.0.0",
        )
    assert zip_path.read_bytes() == b"tampered"
    rebuilt = packaging.build_release(
        output,
        "windows-x86_64",
        formats=("zip", "tar.gz"),
        wheel=False,
        version="2.0.0",
        overwrite=True,
    )
    assert {item["format"]: item["sha256"] for item in rebuilt["artifacts"]} == original_hashes
    assert zip_path.read_bytes() != b"tampered"

    conflicting = tmp_path / "output-file"
    conflicting.write_text("x", encoding="utf8")
    with pytest.raises(FileExistsError, match="not a directory"):
        packaging.build_release(conflicting, version=VERSION)
    bad_output = tmp_path / "bad-format-output"
    with pytest.raises(ValueError, match="Unsupported release format"):
        packaging.build_release(
            bad_output, formats=("zip", "rar"), wheel=True, version=VERSION
        )
    assert not bad_output.exists()


def test_verify_release_detects_directory_tampering(release, tmp_path):
    source = _artifact(release, "dir")
    bundle = tmp_path / "bundle-copy"
    shutil.copytree(source, bundle)
    assert packaging.verify_release(bundle, smoke=False)["ok"] is True

    cli = bundle / "openscissors" / "cli.py"
    original_cli = cli.read_bytes()
    cli.write_bytes(original_cli + b"\n# tampered\n")
    report = packaging.verify_release(bundle, smoke=False)
    assert report["ok"] is False
    assert report["checksums"]["ok"] is False
    assert report["checksums"]["mismatched"] == ["openscissors/cli.py"]
    assert "Bundle checksum verification failed" in report["errors"]
    cli.write_bytes(original_cli)

    extra = bundle / "unexpected.txt"
    extra.write_text("surprise", encoding="utf8")
    report = packaging.verify_release(bundle, smoke=False)
    assert report["ok"] is False
    assert report["checksums"]["unlisted"] == ["unexpected.txt"]
    extra.unlink()

    packaging_py = bundle / "openscissors" / "packaging.py"
    packaging_bytes = packaging_py.read_bytes()
    packaging_py.unlink()
    report = packaging.verify_release(bundle, smoke=False)
    assert report["ok"] is False
    assert report["checksums"]["missing"] == ["openscissors/packaging.py"]
    packaging_py.write_bytes(packaging_bytes)

    if os.name == "posix":
        launcher = bundle / packaging.LAUNCHER_POSIX_NAME
        os.chmod(launcher, 0o644)
        report = packaging.verify_release(bundle, smoke=False)
        assert report["ok"] is False
        assert report["errors"] == ["POSIX launcher is not executable"]
        os.chmod(launcher, 0o755)

    report = packaging.verify_release(bundle, smoke=False, platform="windows-x86_64")
    assert report["ok"] is False
    assert report["errors"] == [
        "Platform mismatch: expected windows-x86_64, found linux-x86_64"
    ]

    checksum_path = bundle / "checksums.sha256"
    original_checksums = checksum_path.read_text(encoding="utf8")
    bad_cases = [
        ("malformed line without separator\n", "Malformed checksum line"),
        ("0" * 64 + "  openscissors/cli.py\n", "Duplicate checksum entry"),
        ("0" * 64 + "  ../escape.txt\n", "Unsafe checksum path"),
        ("xyz  openscissors/cli.py\n", "Malformed checksum digest"),
    ]
    for extra_line, match in bad_cases:
        checksum_path.write_text(original_checksums + extra_line, encoding="utf8")
        with pytest.raises(ValueError, match=match):
            packaging.verify_release(bundle, smoke=False)
    checksum_path.write_text(original_checksums, encoding="utf8")
    checksum_path.unlink()
    with pytest.raises(ValueError, match="missing checksums.sha256"):
        packaging.verify_release(bundle, smoke=False)
    checksum_path.write_text(original_checksums, encoding="utf8")

    index_report = packaging.verify_release(Path(release["output"]), smoke=False)
    assert index_report["ok"] is False
    assert "release-index directory" in index_report["error"]
    empty = tmp_path / "empty-dir"
    empty.mkdir()
    with pytest.raises(ValueError, match="not a release bundle"):
        packaging.verify_release(empty, smoke=False)
    with pytest.raises(FileNotFoundError):
        packaging.verify_release(tmp_path / "missing-bundle", smoke=False)


def test_verify_release_reports_missing_package_data_after_resigning(release, tmp_path):
    bundle = tmp_path / "resigned"
    shutil.copytree(_artifact(release, "dir"), bundle)
    brand = bundle / "openscissors" / "brands" / "academic.json"
    brand.unlink()
    release_path = bundle / "release.json"
    release_data = json.loads(release_path.read_text(encoding="utf8"))
    release_data["files"].pop("openscissors/brands/academic.json")
    release_path.write_text(
        json.dumps(release_data, indent=2, sort_keys=True) + "\n", encoding="utf8"
    )
    checksum_path = bundle / "checksums.sha256"
    kept = []
    for line in checksum_path.read_text(encoding="utf8").splitlines():
        relative = line.split("  ", 1)[1]
        if relative in {"openscissors/brands/academic.json", "release.json"}:
            continue
        kept.append(line)
    kept.append(f"{_sha256(release_path.read_bytes())}  release.json")
    checksum_path.write_text("\n".join(kept) + "\n", encoding="utf8")
    report = packaging.verify_release(bundle, smoke=False)
    assert report["ok"] is False
    assert report["checksums"]["ok"] is True
    assert report["completeness"]["ok"] is False
    assert report["errors"] == ["Package data completeness check failed"]


def _zip_member(path: Path, name: str, data: bytes = b"data", *, mode: int = 0o644, file_type: int = stat.S_IFREG) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo(name)
        info.create_system = 3
        info.external_attr = ((file_type | mode) & 0xFFFF) << 16
        archive.writestr(info, data)
    return path


def _tar_archive(path: Path, entries: list[tuple[str, str, bytes | str]]) -> Path:
    with tarfile.open(path, "w") as archive:
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                data = payload if isinstance(payload, bytes) else payload.encode("utf8")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload)
                archive.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = str(payload)
                archive.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                archive.addfile(info)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                raise AssertionError(kind)
    return path


@pytest.mark.parametrize(
    ("member", "match"),
    [
        ("../escape.txt", "Unsafe archive member"),
        ("/absolute.txt", "Absolute archive member"),
        ("nested/../../escape.txt", "Unsafe archive member"),
    ],
)
def test_verify_rejects_zip_traversal(tmp_path, member, match):
    path = _zip_member(tmp_path / "evil.zip", member, b"payload")
    with pytest.raises(ValueError, match=match):
        packaging.verify_release(path, smoke=False)
    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / "absolute.txt").exists()


def test_verify_rejects_zip_symlink(tmp_path):
    path = _zip_member(
        tmp_path / "symlink.zip",
        "openscissors/link",
        b"../../etc/passwd",
        mode=0o777,
        file_type=stat.S_IFLNK,
    )
    with pytest.raises(ValueError, match="symlink"):
        packaging.verify_release(path, smoke=False)


@pytest.mark.parametrize(
    ("kind", "payload", "match"),
    [
        ("symlink", "/etc/passwd", "link or special file"),
        ("hardlink", "openscissors/cli.py", "link or special file"),
        ("fifo", b"", "link or special file"),
    ],
)
def test_verify_rejects_tar_links_and_special_files(tmp_path, kind, payload, match):
    path = _tar_archive(
        tmp_path / f"evil-{kind}.tar",
        [("openscissors/link", kind, payload)],
    )
    with pytest.raises(ValueError, match=match):
        packaging.verify_release(path, smoke=False)


@pytest.mark.parametrize(
    ("member", "match"),
    [
        ("../escape.txt", "Unsafe archive member"),
        ("/absolute.txt", "Absolute archive member"),
    ],
)
def test_verify_rejects_tar_traversal(tmp_path, member, match):
    path = _tar_archive(tmp_path / "traversal.tar", [(member, "file", b"x")])
    with pytest.raises(ValueError, match=match):
        packaging.verify_release(path, smoke=False)
    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / "absolute.txt").exists()


def test_verify_rejects_archives_without_single_bundle(tmp_path):
    no_bundle = _zip_member(tmp_path / "nobundle.zip", "some/file.txt")
    with pytest.raises(ValueError, match="one release bundle"):
        packaging.verify_release(no_bundle, smoke=False)
    no_bundle_tar = _tar_archive(
        tmp_path / "nobundle.tar", [("some/file.txt", "file", b"hello")]
    )
    with pytest.raises(ValueError, match="one release bundle"):
        packaging.verify_release(no_bundle_tar, smoke=False)
    two = tmp_path / "two.zip"
    with zipfile.ZipFile(two, "w") as archive:
        archive.writestr("a/release.json", "{}")
        archive.writestr("b/release.json", "{}")
    with pytest.raises(ValueError, match="one release bundle"):
        packaging.verify_release(two, smoke=False)
    unsupported = tmp_path / "bundle.rar"
    unsupported.write_bytes(b"rar")
    with pytest.raises(ValueError, match="Unsupported release artifact"):
        packaging.verify_release(unsupported, smoke=False)


def _rewrite_zip(source: Path, destination: Path, transform) -> Path:
    with zipfile.ZipFile(source) as archive:
        entries = [
            (info.filename, archive.read(info.filename))
            for info in archive.infolist()
        ]
    entries = transform(entries)
    with zipfile.ZipFile(destination, "w") as archive:
        for name, data in entries:
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = packaging.DEFAULT_FILE_MODE << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return destination


def test_verify_release_detects_wheel_tampering(release, tmp_path):
    wheel = _artifact(release, "whl")

    tampered = _rewrite_zip(
        wheel,
        tmp_path / "tampered.whl",
        lambda entries: [
            (
                name,
                data + b"\n# tampered\n" if name == "openscissors/player.py" else data,
            )
            for name, data in entries
        ],
    )
    report = packaging.verify_release(tampered, smoke=False)
    assert report["ok"] is False
    assert report["wheel"]["ok"] is False
    assert report["wheel"]["mismatched"] == ["openscissors/player.py"]
    assert "Wheel RECORD verification failed" in report["errors"]

    extra = _rewrite_zip(
        wheel,
        tmp_path / "extra.whl",
        lambda entries: [*entries, ("openscissors/extra.py", b"EXTRA = 1\n")],
    )
    report = packaging.verify_release(extra, smoke=False)
    assert report["ok"] is False
    assert report["wheel"]["unlisted"] == ["openscissors/extra.py"]
    assert "Wheel RECORD verification failed" in report["errors"]

    removed = _rewrite_zip(
        wheel,
        tmp_path / "removed.whl",
        lambda entries: [
            (name, data) for name, data in entries if name != "openscissors/player.py"
        ],
    )
    report = packaging.verify_release(removed, smoke=False)
    assert report["ok"] is False
    assert report["wheel"]["missing"] == ["openscissors/player.py"]
    assert report["completeness"]["ok"] is False

    missing_metadata = _rewrite_zip(
        wheel,
        tmp_path / "missing-metadata.whl",
        lambda entries: [
            (name, data)
            for name, data in entries
            if not name.endswith("/METADATA")
        ],
    )
    with pytest.raises(ValueError, match="missing METADATA"):
        packaging.verify_release(missing_metadata, smoke=False)

    two_dist = _rewrite_zip(
        wheel,
        tmp_path / "two-dist.whl",
        lambda entries: [
            *entries,
            ("other-1.0.dist-info/METADATA", b"Name: other\n"),
        ],
    )
    with pytest.raises(ValueError, match="exactly one .dist-info"):
        packaging.verify_release(two_dist, smoke=False)


@pytest.mark.skipif(os.name != "posix", reason="exercises the POSIX launcher executable")
def test_smoke_verify_launchers_and_failures(release, tmp_path):
    source = _artifact(release, "dir")
    good = tmp_path / "good-bundle"
    shutil.copytree(source, good)

    report = packaging.smoke_verify(good, run_launcher=False)
    assert report["ok"] is True
    assert report["import"]["ok"] is True
    assert report["cli_schema"]["ok"] is True
    assert report["launcher"]["attempted"] is False
    assert report["launcher"]["skipped_reason"] == "disabled"
    assert report["windows_launcher"]["present"] is True
    assert report["windows_launcher"]["content_ok"] is True

    launcher = good / packaging.LAUNCHER_POSIX_NAME
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "OPENSCISSORS_PYTHON": sys.executable,
    }
    run = subprocess.run(
        [str(launcher), "schema"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    schema = json.loads(run.stdout)
    assert "$defs" in schema
    assert "items" in schema

    missing_absolute = tmp_path / "missing-python"
    for python_value, message in (
        (str(missing_absolute), "not executable"),
        ("openscissors-missing-python-command", "not found"),
    ):
        failed = subprocess.run(
            [str(launcher), "schema"],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "OPENSCISSORS_PYTHON": python_value,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert failed.returncode == 127
        assert message in failed.stderr
        assert "OPENSCISSORS_PYTHON" in failed.stderr

    missing_python_report = packaging.smoke_verify(good, python=str(missing_absolute))
    assert missing_python_report["ok"] is False
    assert missing_python_report["import"]["returncode"] == 127
    assert "Failed to launch" in missing_python_report["import"]["stderr"]
    assert missing_python_report["cli_schema"]["ok"] is False
    assert missing_python_report["launcher"]["ok"] is False

    no_package = tmp_path / "no-package"
    shutil.copytree(source, no_package)
    (no_package / "openscissors" / "__init__.py").unlink()
    with pytest.raises(ValueError, match="no openscissors package"):
        packaging.smoke_verify(no_package, run_launcher=False)

    broken = tmp_path / "broken-package"
    shutil.copytree(source, broken)
    (broken / "openscissors" / "__init__.py").write_text(
        "raise RuntimeError('smoke boom')\n", encoding="utf8"
    )
    broken_report = packaging.smoke_verify(broken)
    assert broken_report["ok"] is False
    assert broken_report["import"]["ok"] is False
    assert "smoke boom" in broken_report["import"]["stderr"]
    assert broken_report["cli_schema"]["ok"] is False
    assert broken_report["launcher"]["ok"] is False
    assert broken_report["windows_launcher"]["content_ok"] is True
    verified = packaging.verify_release(broken, smoke=True)
    assert verified["ok"] is False
    assert "Bundle checksum verification failed" in verified["errors"]
    assert "Extracted bundle smoke verification failed" in verified["errors"]

    non_executable = tmp_path / "non-executable"
    shutil.copytree(source, non_executable)
    os.chmod(non_executable / packaging.LAUNCHER_POSIX_NAME, 0o644)
    launcher_report = packaging.smoke_verify(non_executable)
    assert launcher_report["ok"] is False
    assert launcher_report["launcher"]["attempted"] is True
    assert launcher_report["launcher"]["ok"] is False
    assert "not executable" in launcher_report["launcher"]["error"]


def test_optional_tooling_and_cli_helpers(release, tmp_path):
    tools = packaging.optional_tooling()
    for key in ("python", "python_build", "setuptools", "wheel", "pip", "fallback"):
        assert key in tools
    assert tools["python"] == sys.executable
    for key in ("python_build", "setuptools", "wheel", "pip"):
        assert isinstance(tools[key], bool)
    assert "stdlib" in tools["fallback"]

    parser = argparse.ArgumentParser(prog="openscissors")
    commands = parser.add_subparsers(dest="command", required=True)
    packaging.add_commands(commands)

    check_args = parser.parse_args(
        ["release", "check", "--source", str(REPO_PACKAGE), "--strict"]
    )
    check_result = packaging.execute(None, check_args)
    assert check_result["ok"] is True
    assert check_result["counts"]["packages"] == 48

    tools_args = parser.parse_args(["release", "tools"])
    tools_result = packaging.execute(None, tools_args)
    assert tools_result["ok"] is True
    assert isinstance(tools_result["tools"], dict)

    verify_args = parser.parse_args(
        [
            "release",
            "verify",
            str(_artifact(release, "dir")),
            "--no-smoke",
            "--no-launcher",
        ]
    )
    verify_result = packaging.execute(None, verify_args)
    assert verify_result["ok"] is True
    assert verify_result["smoke"] is None

    output = tmp_path / "cli-release"
    build_args = parser.parse_args(
        [
            "release",
            "build",
            str(output),
            "--platform",
            "windows-x86_64",
            "--formats",
            "zip,tgz,zip",
            "--version",
            "3.4.5",
            "--no-wheel",
            "--source",
            str(REPO_ROOT),
        ]
    )
    build_result = packaging.execute(None, build_args)
    assert build_result["ok"] is True
    assert build_result["platform"] == "windows-x86_64"
    assert [item["format"] for item in build_result["artifacts"]] == ["zip", "tar.gz"]
    assert build_result["wheel"] is None
    assert (output / "release-index.json").is_file()
    zip_path = Path(build_result["artifacts"][0]["path"])
    assert zip_path.is_file()
    verify_cli = parser.parse_args(
        [
            "release",
            "verify",
            str(zip_path),
            "--platform",
            "windows-x86_64",
            "--no-smoke",
        ]
    )
    cli_report = packaging.execute(None, verify_cli)
    assert cli_report["ok"] is True, cli_report["errors"]
    assert cli_report["platform"] == "windows-x86_64"

    with pytest.raises(ValueError, match="Unknown release action"):
        packaging.execute(None, argparse.Namespace(release_action="bogus"))


def test_wheel_bootstraps_without_site_packages(tmp_path):
    subprocess.run(
        [
            sys.executable, "-I", "-S", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from openscissors import packaging; "
            "wheel = packaging.build_wheel(sys.argv[2], source=sys.argv[3]); "
            "assert packaging.verify_release(wheel['output'], smoke=False)['ok']",
            str(REPO_PACKAGE.parent), str(tmp_path), str(REPO_ROOT),
        ],
        cwd=tmp_path,
        check=True,
    )
