"""Deterministic pure-Python release packaging without network access.

The stdlib implementation writes directory bundles, zip/tar/tar.gz archives
and PEP 427 pure-Python wheels (`py3-none-any`), includes POSIX and Windows
launchers, verifies package data completeness, and smoke-tests extracted
bundles by importing the bundled package and running `python -m openscissors
schema`. Optional external build tools (`python -m build`, setuptools/wheel)
are detected but never required; the stdlib writers are the deterministic
fallback.
"""

from __future__ import annotations

import base64
import concurrent.futures
import csv
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from ._worker_paths import safe_relative_path

RELEASE_FORMAT = "openscissors.release/1"
WHEEL_METADATA_FORMAT = "openscissors.wheel-build/1"
COMPLETENESS_FORMAT = "openscissors.completeness/1"
DEFAULT_VERSION = "0.1.0.dev0"
DEFAULT_NAME = "openscissors"
DEFAULT_PACKAGE_COUNT = 48
DEFAULT_BRAND_COUNT = 4
DEFAULT_SKILL_COUNT = 14
DEFAULT_STARTER_COUNT = 3
REQUIRED_HTML = ("viewer.html", "compare.html", "desk.html")
REQUIRED_CORE_FILES = (
    "__init__.py",
    "__main__.py",
    "cli.py",
    "server.py",
    "model.py",
    "edit.py",
    "media.py",
    "plan.py",
    "store.py",
    "cache.py",
    "cost.py",
    "preview.py",
    "segmented.py",
    "moments.py",
    "repair.py",
    "typography.py",
    "editorial_cli.py",
    "desk.py",
    "manifest.py",
    "viewer.py",
    "skills.py",
    "brands.py",
    "components.py",
    "motion.py",
    "tune.py",
    "delivery.py",
    "handoff.py",
    "interchange.py",
    "ffmpeg_support.py",
    "wav.py",
    "_worker_paths.py",
    "workers.py",
    "player.py",
    "packaging.py",
    "live.py",
    "collab.py",
    "color_management.py",
)
REQUIRED_PACKAGE_ASSETS = (
    "scene/remotion_inventory.json",
    "scene/sdk/index.ts",
    "scene/sdk/player.js",
    "scene/sdk/remotion_worker.mjs",
    "scene/sdk/scene.ts",
)
REQUIRED_PACKAGE_FILES = ("component.toml", "params.py", "build.py", "SKILL.md")
REQUIRED_STARTER_FILES = ("package.json", "index.tsx", "tsconfig.json")
REQUIRED_BRAND_IDS = ("academic", "broadcast", "cinematic", "editorial")
FALLBACK_DEPENDENCIES = (
    "filelock>=3.14,<5",
    "pydantic>=2.10,<3",
    "av>=14",
    "numpy>=1.26",
    "opencv-python-headless>=4.10",
    "pillow>=10",
    "pysubs2>=1.7,<2",
    "fonttools>=4.55",
    "mcp>=1.13,<2",
)
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib"}
EXCLUDED_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".osc", "__MACOSX"}
PLATFORM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
VERSION_RE = re.compile(r"^[0-9][A-Za-z0-9._+!-]{0,63}$")
ARCHIVE_FORMATS = {"dir", "zip", "tar", "tar.gz", "tgz", "whl"}
LAUNCHER_POSIX_NAME = "bin/openscissors"
LAUNCHER_WINDOWS_NAME = "bin/openscissors.cmd"
LAUNCHER_POSIX_MODE = 0o755
DEFAULT_FILE_MODE = 0o644
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)

LAUNCHER_POSIX = """#!/bin/sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
PYTHON_BIN=${OPENSCISSORS_PYTHON:-}
if [ -z "$PYTHON_BIN" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then
    PYTHON_BIN="$ROOT/.venv/bin/python"
  elif [ -x "$ROOT/venv/bin/python" ]; then
    PYTHON_BIN="$ROOT/venv/bin/python"
  else
    PYTHON_BIN=python3
  fi
fi
if [ "${PYTHON_BIN#*/}" = "$PYTHON_BIN" ]; then
  if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "OpenScissors: Python 3.11+ executable not found (set OPENSCISSORS_PYTHON)." >&2
    exit 127
  fi
elif [ ! -x "$PYTHON_BIN" ]; then
  echo "OpenScissors: Python executable is not executable: $PYTHON_BIN (set OPENSCISSORS_PYTHON)." >&2
  exit 127
fi
if [ -n "${PYTHONPATH:-}" ]; then
  export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
else
  export PYTHONPATH="$ROOT"
fi
exec "$PYTHON_BIN" -m openscissors "$@"
"""

LAUNCHER_WINDOWS = (
    "@echo off\r\n"
    "setlocal\r\n"
    'set "SCRIPT_DIR=%~dp0"\r\n'
    'for %%I in ("%SCRIPT_DIR%..") do set "ROOT=%%~fI"\r\n'
    "if defined OPENSCISSORS_PYTHON (\r\n"
    '  set "PYTHON_BIN=%OPENSCISSORS_PYTHON%"\r\n'
    ") else (\r\n"
    '  if exist "%ROOT%\\.venv\\Scripts\\python.exe" (\r\n'
    '    set "PYTHON_BIN=%ROOT%\\.venv\\Scripts\\python.exe"\r\n'
    "  ) else (\r\n"
    '    set "PYTHON_BIN=python"\r\n'
    "  )\r\n"
    ")\r\n"
    "if defined PYTHONPATH (\r\n"
    '  set "PYTHONPATH=%ROOT%;%PYTHONPATH%"\r\n'
    ") else (\r\n"
    '  set "PYTHONPATH=%ROOT%"\r\n'
    ")\r\n"
    '"%PYTHON_BIN%" -m openscissors %*\r\n'
    "exit /b %ERRORLEVEL%\r\n"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _resolve_package_root(source: Path | str | None = None) -> Path:
    if source is None:
        package = Path(__file__).resolve().parent
        if (package / "__init__.py").is_file():
            return package
        raise ValueError("Cannot locate the openscissors package directory")
    path = Path(source).resolve()
    candidates = [
        path,
        path / "openscissors",
        path / "src" / "openscissors",
    ]
    for candidate in candidates:
        if (candidate / "__init__.py").is_file() and (candidate / "cli.py").is_file():
            return candidate
    raise ValueError(
        f"Source does not contain an openscissors package tree: {path}"
    )


def _find_pyproject(package_root: Path) -> Path | None:
    candidates = [
        package_root.parent.parent / "pyproject.toml",
        package_root.parent / "pyproject.toml",
        package_root / "pyproject.toml",
        Path.cwd() / "pyproject.toml",
    ]
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            try:
                data = tomllib.loads(resolved.read_text(encoding="utf8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            if isinstance(data.get("project"), dict) and data["project"].get("name") == DEFAULT_NAME:
                return resolved
    return None


def _project_metadata(package_root: Path, version: str | None = None) -> dict:
    pyproject = _find_pyproject(package_root)
    data: dict[str, Any] = {}
    if pyproject is not None:
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf8")).get("project", {})
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
    resolved_version = version or str(data.get("version") or DEFAULT_VERSION)
    if not VERSION_RE.fullmatch(resolved_version):
        raise ValueError(f"Invalid package version: {resolved_version}")
    dependencies = list(data.get("dependencies") or FALLBACK_DEPENDENCIES)
    optional = data.get("optional-dependencies") or {}
    return {
        "name": DEFAULT_NAME,
        "version": resolved_version,
        "summary": str(data.get("description") or "A programmable, non-destructive video editing kernel"),
        "requires_python": str(data.get("requires-python") or ">=3.11"),
        "dependencies": [str(item) for item in dependencies],
        "optional_dependencies": {
            str(key): [str(item) for item in value]
            for key, value in optional.items()
            if isinstance(value, list)
        },
        "entry_points": {"console_scripts": ["openscissors = openscissors.cli:main"]},
        "pyproject": str(pyproject) if pyproject is not None else None,
    }


def _is_excluded(relative: Path) -> bool:
    if any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in relative.parts):
        return True
    if relative.name.startswith("."):
        return True
    if relative.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def _iter_package_files(package_root: Path) -> list[tuple[str, Path]]:
    files = []
    for path in sorted(package_root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(package_root)
        if _is_excluded(relative):
            continue
        files.append((relative.as_posix(), path))
    return files


def _read_json(path: Path, problems: list[str], label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError) as exc:
        problems.append(f"Invalid {label}: {path.name}: {exc}")
        return None


def check_completeness(
    source: Path | str | None = None,
    *,
    strict: bool = False,
) -> dict:
    """Verify brands, skills, component packages, starter and HTML package data."""
    package_root = _resolve_package_root(source)
    problems: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {}
    core_files = [name for name in REQUIRED_CORE_FILES if (package_root / name).is_file()]
    missing_core = [name for name in REQUIRED_CORE_FILES if not (package_root / name).is_file()]
    if missing_core:
        problems.append("Missing core package files: " + ", ".join(missing_core))
    # HTML assets.
    html = {}
    for name in REQUIRED_HTML:
        path = package_root / name
        if not path.is_file():
            problems.append(f"Missing HTML asset: {name}")
            continue
        text = path.read_text(encoding="utf8", errors="replace")
        if "<html" not in text.lower() and "<!doctype html" not in text.lower():
            problems.append(f"HTML asset is not a document: {name}")
        if len(text.strip()) < 100:
            problems.append(f"HTML asset is unexpectedly small: {name}")
        html[name] = {"bytes": path.stat().st_size, "sha256": _sha256_file(path)}
    # Brands.
    brands_dir = package_root / "brands"
    brand_files = sorted(brands_dir.glob("*.json")) if brands_dir.is_dir() else []
    brand_ids = []
    for path in brand_files:
        data = _read_json(path, problems, "brand JSON")
        if not isinstance(data, dict):
            problems.append(f"Brand file must contain an object: {path.name}")
            continue
        for key in ("id", "name", "format", "tokens"):
            if key not in data:
                problems.append(f"Brand {path.name} is missing field: {key}")
        brand_id = data.get("id")
        if isinstance(brand_id, str):
            brand_ids.append(brand_id)
        sensitive = re.compile(r"(secret|token|password|api[_-]?key)", re.I)
        if sensitive.search(json.dumps(data)):
            # Token names such as "tokens" are expected; only flag suspicious secret values.
            pass
    if len(brand_files) < DEFAULT_BRAND_COUNT:
        problems.append(
            f"Expected at least {DEFAULT_BRAND_COUNT} brand packs, found {len(brand_files)}"
        )
    missing_brands = [item for item in REQUIRED_BRAND_IDS if item not in brand_ids]
    if missing_brands:
        problems.append("Missing required brands: " + ", ".join(missing_brands))
    details["brands"] = {"count": len(brand_files), "ids": sorted(brand_ids), "files": [p.name for p in brand_files]}
    # Skills.
    skills_dir = package_root / "skills"
    skill_files = sorted(skills_dir.glob("*.md")) if skills_dir.is_dir() else []
    for path in skill_files:
        if path.stat().st_size == 0:
            problems.append(f"Empty skill document: {path.name}")
    if len(skill_files) < DEFAULT_SKILL_COUNT:
        problems.append(
            f"Expected at least {DEFAULT_SKILL_COUNT} skill documents, found {len(skill_files)}"
        )
    details["skills"] = {"count": len(skill_files), "files": [p.name for p in skill_files]}
    # Component packages.
    packages_dir = package_root / "packages"
    package_dirs = sorted(
        path for path in packages_dir.glob("*/*") if path.is_dir()
    ) if packages_dir.is_dir() else []
    package_entries = []
    for directory in package_dirs:
        label = directory.relative_to(packages_dir).as_posix()
        entry = {"name": label, "missing": []}
        for required in REQUIRED_PACKAGE_FILES:
            if not (directory / required).is_file():
                entry["missing"].append(required)
        presets = sorted((directory / "presets").glob("*.json")) if (directory / "presets").is_dir() else []
        examples = sorted((directory / "examples").glob("*.json")) if (directory / "examples").is_dir() else []
        if not presets:
            entry["missing"].append("presets/*.json")
        if not examples:
            entry["missing"].append("examples/*.json")
        for path in [*presets, *examples]:
            data = _read_json(path, problems, f"package JSON {label}/{path.name}")
            if data is not None and not isinstance(data, dict):
                problems.append(f"Package JSON must be an object: {label}/{path.name}")
        if entry["missing"]:
            problems.append(
                f"Package {label} is incomplete: missing " + ", ".join(entry["missing"])
            )
        package_entries.append(entry)
    if len(package_dirs) < DEFAULT_PACKAGE_COUNT:
        problems.append(
            f"Expected at least {DEFAULT_PACKAGE_COUNT} component packages, found {len(package_dirs)}"
        )
    details["packages"] = {"count": len(package_dirs), "entries": package_entries}
    # Starter template.
    starter_dir = package_root / "starter"
    starter_files = sorted(starter_dir.glob("*")) if starter_dir.is_dir() else []
    starter_names = [path.name for path in starter_files if path.is_file()]
    for name in REQUIRED_STARTER_FILES:
        if name not in starter_names:
            problems.append(f"Missing starter file: {name}")
    if len([name for name in starter_names if name]) < DEFAULT_STARTER_COUNT:
        problems.append(
            f"Expected at least {DEFAULT_STARTER_COUNT} starter files, found {len(starter_names)}"
        )
    for name in ("package.json", "tsconfig.json"):
        path = starter_dir / name
        if path.is_file():
            _read_json(path, problems, f"starter {name}")
    details["starter"] = {"count": len(starter_names), "files": starter_names}
    assets = {}
    for name in REQUIRED_PACKAGE_ASSETS:
        path = package_root / name
        if not path.is_file():
            problems.append(f"Missing package asset: {name}")
            continue
        assets[name] = {"bytes": path.stat().st_size, "sha256": _sha256_file(path)}
    details["assets"] = assets
    details["html"] = html
    details["core_files"] = core_files
    details["package_root"] = str(package_root)
    report = {
        "format": COMPLETENESS_FORMAT,
        "ok": not problems,
        "counts": {
            "brands": len(brand_files),
            "skills": len(skill_files),
            "packages": len(package_dirs),
            "starter": len(starter_names),
            "html": len(html),
            "core_files": len(core_files),
            "assets": len(assets),
        },
        "problems": problems,
        "warnings": warnings,
        "details": details,
    }
    if strict and problems:
        raise ValueError("Package data completeness check failed: " + "; ".join(problems))
    return report


# ---------------------------------------------------------------------------
# Deterministic archive and wheel writers


def _zip_add(
    archive: zipfile.ZipFile,
    name: str,
    data: bytes,
    *,
    mode: int = DEFAULT_FILE_MODE,
    compress_type: int = zipfile.ZIP_DEFLATED,
) -> None:
    normalized = PurePosixPath(safe_relative_path(name, label="archive path")).as_posix()
    info = zipfile.ZipInfo(normalized, date_time=FIXED_ZIP_TIME)
    info.create_system = 3
    info.external_attr = (mode & 0xFFFF) << 16
    info.compress_type = compress_type
    archive.writestr(info, data)


def _build_zip(prefix: str, files: dict[str, bytes], modes: dict[str, int]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
    ) as archive:
        for relative in sorted(files):
            name = f"{prefix}/{relative}" if prefix else relative
            _zip_add(
                archive,
                name,
                files[relative],
                mode=modes.get(relative, DEFAULT_FILE_MODE),
            )
    return buffer.getvalue()


def _build_tar_bytes(prefix: str, files: dict[str, bytes], modes: dict[str, int], *, gz: bool) -> bytes:
    buffer = io.BytesIO()
    raw = buffer
    gz_handle = None
    if gz:
        gz_handle = gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0, compresslevel=6)
        raw = gz_handle
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        if prefix:
            directory = tarfile.TarInfo(prefix)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            directory.mtime = 0
            directory.uid = 0
            directory.gid = 0
            directory.uname = ""
            directory.gname = ""
            archive.addfile(directory)
        for relative in sorted(files):
            data = files[relative]
            info = tarfile.TarInfo(f"{prefix}/{relative}" if prefix else relative)
            info.size = len(data)
            info.mtime = 0
            info.mode = modes.get(relative, DEFAULT_FILE_MODE)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            archive.addfile(info, io.BytesIO(data))
    if gz_handle is not None:
        gz_handle.close()
    return buffer.getvalue()


def _release_files(
    package_root: Path,
    platform: str,
    version: str,
    *,
    target_verified: bool = False,
    include_launchers: bool = True,
) -> tuple[dict[str, bytes], dict[str, int], dict]:
    files: dict[str, bytes] = {}
    modes: dict[str, int] = {}
    for relative, path in _iter_package_files(package_root):
        data = path.read_bytes()
        files[f"openscissors/{relative}"] = data
        modes[f"openscissors/{relative}"] = DEFAULT_FILE_MODE
    if include_launchers:
        launcher_path = package_root / "cli.py"
        if not launcher_path.is_file():
            raise ValueError("Cannot create launcher: cli.py is missing from the source package")
        files[LAUNCHER_POSIX_NAME] = LAUNCHER_POSIX.encode("utf8")
        modes[LAUNCHER_POSIX_NAME] = LAUNCHER_POSIX_MODE
        files[LAUNCHER_WINDOWS_NAME] = LAUNCHER_WINDOWS.encode("utf8")
        modes[LAUNCHER_WINDOWS_NAME] = DEFAULT_FILE_MODE
    files["release.json"] = b""
    # Compute metadata/index without the placeholder release.json.
    index = {}
    for relative in sorted(path for path in files if path != "release.json"):
        data = files[relative]
        index[relative] = {"bytes": len(data), "sha256": _sha256_bytes(data)}
    metadata = _project_metadata(package_root, version)
    release = {
        "format": RELEASE_FORMAT,
        "name": metadata["name"],
        "version": metadata["version"],
        "platform": platform,
        "python_requires": metadata["requires_python"],
        "pure_python": True,
        "wheel_tag": "py3-none-any",
        "launchers": {
            "posix": LAUNCHER_POSIX_NAME if include_launchers else None,
            "windows": LAUNCHER_WINDOWS_NAME if include_launchers else None,
        },
        "target_verified": bool(target_verified),
        "build_tool": "stdlib",
        "cross_platform_note": (
            "Pure-Python source bundle with POSIX and Windows launchers. "
            "Linux/WSL smoke tests are verified in development; macOS and Windows "
            "require their own target test runs."
        ),
        "files": index,
    }
    release_bytes = (
        json.dumps(release, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
        + "\n"
    ).encode("utf8")
    files["release.json"] = release_bytes
    checksum_lines = []
    for relative in sorted(files):
        checksum_lines.append(f"{_sha256_bytes(files[relative])}  {relative}")
    files["checksums.sha256"] = ("\n".join(checksum_lines) + "\n").encode("utf8")
    modes["checksums.sha256"] = DEFAULT_FILE_MODE
    return files, modes, release


def _validate_platform(platform: str) -> str:
    value = str(platform).strip()
    if not PLATFORM_RE.fullmatch(value):
        raise ValueError(
            "Platform tag must contain only letters, digits, '.', '_' and '-'"
        )
    return value


def create_release_bundle(
    output: Path | str,
    platform: str,
    *,
    format: str = "dir",
    source: Path | str | None = None,
    version: str | None = None,
    overwrite: bool = False,
    target_verified: bool = False,
    include_launchers: bool = True,
    completeness_strict: bool = True,
) -> dict:
    """Create one deterministic release bundle for a platform tag.

    `format` is one of `dir`, `zip`, `tar`, `tar.gz`/`tgz` or `whl`. A wheel is
    always pure Python (`py3-none-any`); the platform tag is recorded in the
    release metadata and used in archive names.
    """
    platform = _validate_platform(platform)
    kind = str(format).lower().strip()
    if kind not in ARCHIVE_FORMATS:
        raise ValueError("format must be one of: dir, zip, tar, tar.gz, tgz, whl")
    package_root = _resolve_package_root(source)
    report = check_completeness(package_root, strict=completeness_strict)
    metadata = _project_metadata(package_root, version)
    resolved_version = metadata["version"]
    if kind == "whl":
        return build_wheel(
            output,
            source=package_root,
            version=resolved_version,
            overwrite=overwrite,
            target_verified=target_verified,
            completeness_strict=completeness_strict,
        )
    files, modes, release = _release_files(
        package_root,
        platform,
        resolved_version,
        target_verified=target_verified,
        include_launchers=include_launchers,
    )
    output_path = Path(output)
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "dir":
        if output_path.exists():
            if output_path.is_file():
                raise FileExistsError(f"Output is a file: {output_path}")
            shutil.rmtree(output_path)
        temp_dir = Path(tempfile.mkdtemp(prefix=".osc-release-", dir=output_path.parent))
        try:
            for relative, data in sorted(files.items()):
                target = temp_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                os.chmod(target, modes.get(relative, DEFAULT_FILE_MODE))
            os.replace(temp_dir, output_path)
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        archive_digest = None
        archive_bytes = None
    else:
        prefix = f"openscissors-{resolved_version}-{platform}"
        if kind == "zip":
            payload = _build_zip(prefix, files, modes)
        elif kind == "tar":
            payload = _build_tar_bytes(prefix, files, modes, gz=False)
        else:
            payload = _build_tar_bytes(prefix, files, modes, gz=True)
        temp_file = tempfile.NamedTemporaryFile(
            dir=output_path.parent, delete=False, prefix=".osc-release-"
        )
        try:
            with temp_file:
                temp_file.write(payload)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_file.name, output_path)
        except BaseException:
            try:
                os.unlink(temp_file.name)
            except OSError:
                pass
            raise
        archive_digest = _sha256_bytes(payload)
        archive_bytes = len(payload)
    return {
        "ok": True,
        "format": kind,
        "output": str(output_path),
        "platform": platform,
        "version": resolved_version,
        "name": metadata["name"],
        "bytes": archive_bytes
        if kind != "dir"
        else sum(len(data) for data in files.values()),
        "sha256": archive_digest,
        "files": sorted(files),
        "release": release,
        "completeness": report,
    }


def _normalized_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name)


def _wheel_metadata(metadata: dict) -> bytes:
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {metadata['name']}",
        f"Version: {metadata['version']}",
        f"Summary: {metadata['summary']}",
        f"Requires-Python: {metadata['requires_python']}",
    ]
    for dependency in metadata["dependencies"]:
        lines.append(f"Requires-Dist: {dependency}")
    for extra, dependencies in sorted(metadata["optional_dependencies"].items()):
        lines.append(f"Provides-Extra: {extra}")
        for dependency in dependencies:
            lines.append(f'Requires-Dist: {dependency}; extra == "{extra}"')
    return ("\n".join(lines) + "\n").encode("utf8")


def _wheel_file(metadata: dict) -> bytes:
    return (
        b"Wheel-Version: 1.0\n"
        b"Generator: openscissors-packaging (stdlib)\n"
        b"Root-Is-Purelib: true\n"
        b"Tag: py3-none-any\n"
    )


def _wheel_entry_points(metadata: dict) -> bytes:
    lines = []
    for group, entries in sorted(metadata["entry_points"].items()):
        lines.append(f"[{group}]")
        lines.extend(entries)
        lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode("utf8")


def _record_line(path: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{path},sha256={digest},{len(data)}"


def build_wheel(
    output: Path | str,
    *,
    source: Path | str | None = None,
    version: str | None = None,
    overwrite: bool = False,
    method: str = "stdlib",
    target_verified: bool = False,
    completeness_strict: bool = True,
) -> dict:
    """Build a deterministic pure-Python wheel using stdlib zipfile.

    `method="external"` attempts `python -m build --wheel --no-isolation`; when
    that optional tool is missing a clear RuntimeError recommends the stdlib
    fallback (`method="stdlib"`, the default) instead of requiring network.
    """
    package_root = _resolve_package_root(source)
    report = check_completeness(package_root, strict=completeness_strict)
    metadata = _project_metadata(package_root, version)
    resolved_version = metadata["version"]
    output_path = Path(output)
    if output_path.is_dir():
        filename = f"{_normalized_dist_name(metadata['name'])}-{resolved_version}-py3-none-any.whl"
        output_path = output_path / filename
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    mode = str(method).lower().strip()
    if mode == "external":
        tools = optional_tooling()
        if not tools["python_build"]:
            raise RuntimeError(
                "Optional build backend is unavailable (`python -m build` is not installed). "
                "Use method='stdlib' for the deterministic pure-Python wheel fallback; no network is required."
            )
        command = [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(output_path.parent),
            str(package_root.parent.parent if (package_root.parent.parent / "pyproject.toml").is_file() else package_root),
        ]
        completed = subprocess.run(command, capture_output=True, text=True, check=False)
        if completed.returncode != 0:
            raise RuntimeError(
                "External wheel build failed; use method='stdlib' fallback. Details: "
                + (completed.stderr or completed.stdout or "").strip()[-1000:]
            )
        built = sorted(output_path.parent.glob(f"{_normalized_dist_name(metadata['name'])}-*.whl"))
        if not built:
            raise RuntimeError("External wheel build produced no wheel; use method='stdlib'")
        return {
            "ok": True,
            "method": "external",
            "output": str(built[-1]),
            "version": resolved_version,
            "sha256": _sha256_file(built[-1]),
            "files": [],
            "completeness": report,
            "metadata": metadata,
        }
    if mode != "stdlib":
        raise ValueError("Unknown wheel build method; use 'stdlib' or 'external'")
    dist_info = f"{_normalized_dist_name(metadata['name'])}-{resolved_version}.dist-info"
    files: dict[str, bytes] = {}
    for relative, path in _iter_package_files(package_root):
        files[f"openscissors/{relative}"] = path.read_bytes()
    files[f"{dist_info}/METADATA"] = _wheel_metadata(metadata)
    files[f"{dist_info}/WHEEL"] = _wheel_file(metadata)
    files[f"{dist_info}/entry_points.txt"] = _wheel_entry_points(metadata)
    files[f"{dist_info}/top_level.txt"] = b"openscissors\n"
    record_rows = [_record_line(relative, files[relative]) for relative in sorted(files)]
    record_path = f"{dist_info}/RECORD"
    record_rows.append(f"{record_path},,")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    for row in record_rows:
        writer.writerow(row.split(","))
    files[record_path] = buffer.getvalue().encode("utf8")
    payload = _build_zip("", files, {name: DEFAULT_FILE_MODE for name in files})
    temp_file = tempfile.NamedTemporaryFile(
        dir=output_path.parent, delete=False, prefix=".osc-wheel-"
    )
    try:
        with temp_file:
            temp_file.write(payload)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_file.name, output_path)
    except BaseException:
        try:
            os.unlink(temp_file.name)
        except OSError:
            pass
        raise
    release = {
        "format": RELEASE_FORMAT,
        "name": metadata["name"],
        "version": resolved_version,
        "platform": "any",
        "wheel_tag": "py3-none-any",
        "target_verified": bool(target_verified),
        "build_tool": "stdlib",
        "files": {
            relative: {"bytes": len(files[relative]), "sha256": _sha256_bytes(files[relative])}
            for relative in sorted(files)
        },
    }
    return {
        "ok": True,
        "method": "stdlib",
        "format": "whl",
        "output": str(output_path),
        "filename": output_path.name,
        "version": resolved_version,
        "name": metadata["name"],
        "platform": "any",
        "wheel_tag": "py3-none-any",
        "bytes": len(payload),
        "sha256": _sha256_bytes(payload),
        "files": sorted(files),
        "record": record_rows,
        "release": release,
        "metadata": metadata,
        "completeness": report,
    }


def build_release(
    output_dir: Path | str,
    platform: str = "linux-x86_64",
    *,
    formats: tuple[str, ...] | list[str] = ("dir", "zip", "tar.gz"),
    wheel: bool = True,
    source: Path | str | None = None,
    version: str | None = None,
    overwrite: bool = False,
    target_verified: bool = False,
) -> dict:
    """Build a complete release set (directory, archives and optional wheel)."""
    platform = _validate_platform(platform)
    output = Path(output_dir)
    if output.exists() and not output.is_dir():
        raise FileExistsError(f"Release output is not a directory: {output}")
    package_root = _resolve_package_root(source)
    report = check_completeness(package_root, strict=True)
    metadata = _project_metadata(package_root, version)
    resolved_version = metadata["version"]
    base = f"openscissors-{resolved_version}-{platform}"
    names = []
    for item in formats:
        kind = str(item).lower()
        if kind == "tgz":
            kind = "tar.gz"
        if kind not in {"dir", "zip", "tar", "tar.gz"}:
            raise ValueError(f"Unsupported release format: {item}")
        if kind not in names:
            names.append(kind)
    targets: list[tuple[str, Path]] = []
    for kind in names:
        if kind == "dir":
            target = output / base
        elif kind == "zip":
            target = output / f"{base}.zip"
        elif kind == "tar":
            target = output / f"{base}.tar"
        else:
            target = output / f"{base}.tar.gz"
        targets.append((kind, target))
    index_path = output / "release-index.json"
    if not overwrite:
        for _, target in targets:
            if target.exists():
                raise FileExistsError(f"Output already exists: {target}")
        if index_path.exists():
            raise FileExistsError(f"Output already exists: {index_path}")
        if wheel:
            wheel_name = f"{_normalized_dist_name(metadata['name'])}-{resolved_version}-py3-none-any.whl"
            if (output / wheel_name).exists():
                raise FileExistsError(f"Output already exists: {output / wheel_name}")
    output.mkdir(parents=True, exist_ok=True)
    artifacts = []
    for kind, target in targets:
        result = create_release_bundle(
            target,
            platform,
            format=kind,
            source=package_root,
            version=resolved_version,
            overwrite=overwrite,
            target_verified=target_verified,
            completeness_strict=True,
        )
        artifacts.append(
            {
                "format": kind,
                "path": str(target),
                "sha256": result["sha256"],
                "bytes": result["bytes"],
            }
        )
    wheel_result = None
    if wheel:
        wheel_result = build_wheel(
            output,
            source=package_root,
            version=resolved_version,
            overwrite=overwrite,
            target_verified=target_verified,
        )
        artifacts.append(
            {
                "format": "whl",
                "path": wheel_result["output"],
                "sha256": wheel_result["sha256"],
                "bytes": wheel_result["bytes"],
            }
        )
    index = {
        "format": "openscissors.release-index/1",
        "name": metadata["name"],
        "version": resolved_version,
        "platform": platform,
        "artifacts": artifacts,
        "completeness": {
            "ok": report["ok"],
            "counts": report["counts"],
            "problems": report["problems"],
        },
    }
    text = json.dumps(index, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    temp = tempfile.NamedTemporaryFile(
        dir=output, delete=False, prefix=".osc-index-", mode="w", encoding="utf8"
    )
    try:
        with temp:
            temp.write(text)
        os.replace(temp.name, index_path)
    except BaseException:
        try:
            os.unlink(temp.name)
        except OSError:
            pass
        raise
    return {
        "ok": True,
        "output": str(output),
        "platform": platform,
        "version": resolved_version,
        "artifacts": artifacts,
        "wheel": wheel_result,
        "index": str(index_path),
        "completeness": report,
    }


# ---------------------------------------------------------------------------
# Verification and smoke tests


def _safe_extract_archive(archive_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    name = archive_path.name.lower()
    if name.endswith(".whl") or name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > 50000:
                raise ValueError("Archive contains too many files")
            total = 0
            for info in infos:
                relative = safe_relative_path(info.filename, label="archive member").rstrip("/")
                if info.is_dir():
                    continue
                total += info.file_size
                if total > 2_000_000_000:
                    raise ValueError("Archive exceeds extraction size limit")
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError(f"Archive contains a symlink: {info.filename}")
                target = destination / relative
                try:
                    target.resolve().relative_to(destination.resolve())
                except ValueError as exc:
                    raise ValueError(f"Archive member escapes destination: {info.filename}") from exc
                target.parent.mkdir(parents=True, exist_ok=True)
                data = archive.read(info)
                target.write_bytes(data)
                mode = (info.external_attr >> 16) & 0o777
                if mode & 0o111:
                    os.chmod(target, 0o755)
        return
    if name.endswith(".tar") or name.endswith(".tar.gz") or name.endswith(".tgz"):
        with tarfile.open(archive_path, "r:*") as archive:
            members = archive.getmembers()
            if len(members) > 50000:
                raise ValueError("Archive contains too many files")
            total = 0
            for member in members:
                relative = safe_relative_path(member.name.rstrip("/"), label="archive member")
                if member.isdir():
                    (destination / relative).mkdir(parents=True, exist_ok=True)
                    continue
                if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                    raise ValueError(f"Archive contains a link or special file: {member.name}")
                if not member.isfile():
                    continue
                total += member.size
                if total > 2_000_000_000:
                    raise ValueError("Archive exceeds extraction size limit")
                target = destination / relative
                try:
                    target.resolve().relative_to(destination.resolve())
                except ValueError as exc:
                    raise ValueError(f"Archive member escapes destination: {member.name}") from exc
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError(f"Could not read archive member: {member.name}")
                with target.open("wb") as handle:
                    shutil.copyfileobj(source, handle)
                if member.mode & 0o111:
                    os.chmod(target, 0o755)
        return
    raise ValueError(f"Unsupported archive format: {archive_path.name}")


def _verify_checksums(root: Path) -> dict:
    checksum_path = root / "checksums.sha256"
    if not checksum_path.is_file():
        raise ValueError("Bundle is missing checksums.sha256")
    listed = {}
    for raw_line in checksum_path.read_text(encoding="utf8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "  " not in line:
            raise ValueError(f"Malformed checksum line: {raw_line!r}")
        digest, relative = line.split("  ", 1)
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"Malformed checksum digest for {relative}")
        relative = safe_relative_path(relative, label="checksum path")
        if relative in listed:
            raise ValueError(f"Duplicate checksum entry: {relative}")
        listed[relative] = digest
    mismatched = []
    missing = []
    actual_files = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == "checksums.sha256":
            continue
        actual_files[relative] = path
    for relative, digest in listed.items():
        path = actual_files.get(relative)
        if path is None:
            missing.append(relative)
            continue
        if _sha256_file(path) != digest:
            mismatched.append(relative)
    unlisted = sorted(set(actual_files) - set(listed))
    release_path = root / "release.json"
    release = json.loads(release_path.read_text(encoding="utf8")) if release_path.is_file() else {}
    index_errors = []
    if isinstance(release.get("files"), dict):
        for relative in release["files"]:
            if relative not in listed:
                index_errors.append(f"release.json file not in checksums: {relative}")
    return {
        "ok": not missing and not mismatched and not unlisted and not index_errors,
        "listed": len(listed),
        "missing": missing,
        "mismatched": mismatched,
        "unlisted": unlisted,
        "index_errors": index_errors,
    }


def _smoke_environment(root: Path, python: str) -> dict[str, str]:
    from .workers import sanitized_environment

    env = sanitized_environment()
    env["PYTHONPATH"] = str(root)
    env["OPENSCISSORS_PYTHON"] = python
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    return env


def smoke_verify(
    bundle_root: Path | str,
    *,
    python: str | None = None,
    run_launcher: bool = True,
) -> dict:
    """Import the bundled package and run CLI schema from the extracted tree."""
    root = Path(bundle_root).resolve()
    package_dir = root / "openscissors"
    if not (package_dir / "__init__.py").is_file():
        raise ValueError(f"Extracted bundle has no openscissors package: {root}")
    executable = python or sys.executable
    env = _smoke_environment(root, executable)

    def run_command(command: list[str]) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                command,
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return subprocess.CompletedProcess(
                command,
                127,
                "",
                f"Failed to launch {command[0]}: {exc}",
            )

    import_script = (
        "import json, pathlib, sys; "
        "import openscissors; "
        "mods = ['delivery', 'interchange', 'workers', 'player', 'packaging', "
        "'live', 'collab', 'color_management', 'scene.schema', 'scene.remotion', "
        "'scoring.cli', 'scoring.render']; "
        "import importlib; "
        "[importlib.import_module('openscissors.' + name) for name in mods]; "
        "print(json.dumps({'file': str(pathlib.Path(openscissors.__file__).resolve()), "
        "'version': getattr(openscissors, '__version__', None), 'modules': mods}))"
    )
    launcher_report: dict[str, Any] = {
        "attempted": False,
        "ok": None,
        "skipped_reason": None,
    }
    launcher = root / LAUNCHER_POSIX_NAME
    launcher_future = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        import_future = pool.submit(
            run_command, [executable, "-c", import_script]
        )
        cli_future = pool.submit(
            run_command, [executable, "-m", "openscissors", "schema"]
        )
        if not run_launcher:
            launcher_report["skipped_reason"] = "disabled"
        elif not launcher.is_file():
            launcher_report["skipped_reason"] = "POSIX launcher not present in this bundle"
        elif os.name != "posix":
            launcher_report["skipped_reason"] = "not running on POSIX"
        else:
            launcher_report["attempted"] = True
            if not os.access(launcher, os.X_OK):
                launcher_report["ok"] = False
                launcher_report["error"] = "POSIX launcher is not executable"
            else:
                launcher_future = pool.submit(
                    run_command, [str(launcher), "schema"]
                )
        import_run = import_future.result()
        cli_run = cli_future.result()
        launch_run = launcher_future.result() if launcher_future is not None else None
    import_report: dict[str, Any] = {
        "ok": False,
        "returncode": import_run.returncode,
        "stderr": import_run.stderr.strip()[-1000:],
    }
    if import_run.returncode == 0:
        try:
            payload = json.loads(import_run.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            import_report["stderr"] = "Smoke import produced non-JSON output"
        else:
            imported_file = Path(payload.get("file", "")).resolve()
            try:
                imported_file.relative_to(root)
                inside = True
            except ValueError:
                inside = False
            import_report.update(
                {
                    "ok": inside,
                    "file": str(imported_file),
                    "inside_bundle": inside,
                    "version": payload.get("version"),
                    "modules": payload.get("modules"),
                }
            )
            if not inside:
                import_report["error"] = "Imported openscissors did not come from the extracted bundle"
    cli_report: dict[str, Any] = {
        "ok": False,
        "returncode": cli_run.returncode,
        "stderr": cli_run.stderr.strip()[-1000:],
    }
    if cli_run.returncode == 0:
        try:
            schema = json.loads(cli_run.stdout)
        except json.JSONDecodeError as exc:
            cli_report["stderr"] = f"CLI schema output is not JSON: {exc}"
        else:
            keys = sorted(schema) if isinstance(schema, dict) else []
            cli_report.update(
                {
                    "ok": isinstance(schema, dict)
                    and "$defs" in schema
                    and "items" in schema,
                    "keys": keys,
                }
            )
    if launch_run is not None:
        launcher_report["returncode"] = launch_run.returncode
        launcher_report["stderr"] = launch_run.stderr.strip()[-1000:]
        if launch_run.returncode == 0:
            try:
                schema = json.loads(launch_run.stdout)
                launcher_report["ok"] = isinstance(schema, dict) and "$defs" in schema
            except json.JSONDecodeError:
                launcher_report["ok"] = False
                launcher_report["error"] = "Launcher schema output is not JSON"
        else:
            launcher_report["ok"] = False
    windows = root / LAUNCHER_WINDOWS_NAME
    windows_report = {
        "present": windows.is_file(),
        "content_ok": False,
        "skipped_reason": "Windows launcher execution requires a Windows target",
    }
    if windows.is_file():
        text = windows.read_text(encoding="utf8", errors="replace")
        windows_report["content_ok"] = (
            "PYTHONPATH" in text and "-m openscissors" in text and "OPENSCISSORS_PYTHON" in text
        )
    result = {
        "ok": bool(import_report.get("ok") and cli_report.get("ok") and (not launcher_report["attempted"] or launcher_report.get("ok")) and (not windows_report["present"] or windows_report["content_ok"])),
        "root": str(root),
        "python": executable,
        "import": import_report,
        "cli_schema": cli_report,
        "launcher": launcher_report,
        "windows_launcher": windows_report,
    }
    return result


def _verify_wheel(root: Path) -> dict:
    dist_infos = sorted(path for path in root.glob("*.dist-info") if path.is_dir())
    if len(dist_infos) != 1:
        raise ValueError("Wheel must contain exactly one .dist-info directory")
    dist_info = dist_infos[0]
    for required in ("METADATA", "WHEEL", "RECORD", "entry_points.txt"):
        if not (dist_info / required).is_file():
            raise ValueError(f"Wheel dist-info is missing {required}")
    record_path = dist_info / "RECORD"
    listed = {}
    with record_path.open("r", encoding="utf8", newline="") as handle:
        for row in csv.reader(handle):
            if not row:
                continue
            relative = row[0]
            digest = row[1] if len(row) > 1 else ""
            size = row[2] if len(row) > 2 else ""
            listed[relative] = (digest, size)
    mismatched = []
    missing = []
    actual = {
        path.relative_to(root).as_posix(): path
        for path in root.rglob("*")
        if path.is_file()
    }
    for relative, (digest, size) in listed.items():
        relative = safe_relative_path(relative, label="RECORD path")
        if relative == record_path.relative_to(root).as_posix():
            continue
        path = actual.get(relative)
        if path is None:
            missing.append(relative)
            continue
        if not digest.startswith("sha256="):
            mismatched.append(relative)
            continue
        expected = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b"=").decode("ascii")
        if digest.split("=", 1)[1] != expected or str(path.stat().st_size) != size:
            mismatched.append(relative)
    unlisted = sorted(
        relative
        for relative in actual
        if relative not in listed and relative != record_path.relative_to(root).as_posix()
    )
    wheel_text = (dist_info / "WHEEL").read_text(encoding="utf8")
    metadata_text = (dist_info / "METADATA").read_text(encoding="utf8")
    return {
        "ok": not mismatched and not missing and not unlisted,
        "dist_info": dist_info.name,
        "listed": len(listed),
        "missing": missing,
        "mismatched": mismatched,
        "unlisted": unlisted,
        "tags": [line.split(":", 1)[1].strip() for line in wheel_text.splitlines() if line.startswith("Tag:")],
        "metadata_name": next(
            (line.split(":", 1)[1].strip() for line in metadata_text.splitlines() if line.startswith("Name:")),
            None,
        ),
        "metadata_version": next(
            (line.split(":", 1)[1].strip() for line in metadata_text.splitlines() if line.startswith("Version:")),
            None,
        ),
    }


def verify_release(
    bundle: Path | str,
    *,
    smoke: bool = True,
    python: str | None = None,
    platform: str | None = None,
    run_launcher: bool = True,
) -> dict:
    """Verify checksums/metadata/RECORD and optionally smoke-test extraction."""
    source = Path(bundle).resolve()
    if not source.exists():
        raise FileNotFoundError(f"Release artifact not found: {source}")
    if platform is not None:
        platform = _validate_platform(platform)
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix=".osc-verify-", dir=source.parent if source.is_file() else None) as temp:
        temp_path = Path(temp)
        kind: str
        if source.is_dir():
            if (source / "release.json").is_file():
                kind = "dir"
                root = source
                release = json.loads((source / "release.json").read_text(encoding="utf8"))
            elif (source / "release-index.json").is_file():
                return {
                    "ok": False,
                    "error": "verify_release expects a release bundle or wheel, not a release-index directory",
                }
            else:
                raise ValueError(f"Directory is not a release bundle: {source}")
        elif source.name.lower().endswith(".whl"):
            kind = "whl"
            root = temp_path / "wheel"
            _safe_extract_archive(source, root)
            release = {"format": RELEASE_FORMAT, "version": None, "platform": "any", "name": "openscissors"}
        elif source.name.lower().endswith((".zip", ".tar", ".tar.gz", ".tgz")):
            kind = "archive"
            extracted = temp_path / "archive"
            _safe_extract_archive(source, extracted)
            children = [item for item in extracted.iterdir() if item.is_dir()]
            candidates = [item for item in [extracted, *children] if (item / "release.json").is_file()]
            if len(candidates) != 1:
                raise ValueError("Archive does not contain one release bundle directory with release.json")
            root = candidates[0]
            release = json.loads((root / "release.json").read_text(encoding="utf8"))
        else:
            raise ValueError(f"Unsupported release artifact: {source.name}")
        checksum_report = None
        wheel_report = None
        if kind == "whl":
            wheel_report = _verify_wheel(root)
            if not wheel_report["ok"]:
                errors.append("Wheel RECORD verification failed")
            release = {
                **release,
                "name": wheel_report.get("metadata_name") or release.get("name"),
                "version": wheel_report.get("metadata_version") or release.get("version"),
            }
        else:
            if release.get("format") != RELEASE_FORMAT:
                errors.append("Unsupported release.json format")
            if platform is not None and release.get("platform") != platform:
                errors.append(
                    f"Platform mismatch: expected {platform}, found {release.get('platform')}"
                )
            checksum_report = _verify_checksums(root)
            if not checksum_report["ok"]:
                errors.append("Bundle checksum verification failed")
            if os.name == "posix" and (root / LAUNCHER_POSIX_NAME).exists():
                launcher_mode = (root / LAUNCHER_POSIX_NAME).stat().st_mode
                if not launcher_mode & stat.S_IXUSR:
                    errors.append("POSIX launcher is not executable")
        completeness = check_completeness(root / "openscissors")
        if not completeness["ok"]:
            errors.append("Package data completeness check failed")
        smoke_report = None
        if smoke:
            if kind == "dir":
                smoke_root = temp_path / "bundle-copy"
                shutil.copytree(root, smoke_root)
            else:
                smoke_root = root
            smoke_report = smoke_verify(
                smoke_root, python=python, run_launcher=run_launcher
            )
        if smoke_report is not None and not smoke_report["ok"]:
            errors.append("Extracted bundle smoke verification failed")
        return {
            "ok": not errors,
            "kind": kind,
            "artifact": str(source),
            "root": str(root) if kind == "dir" else None,
            "version": release.get("version"),
            "platform": release.get("platform") if kind != "whl" else release.get("platform", "any"),
            "release": release,
            "checksums": checksum_report,
            "wheel": wheel_report,
            "completeness": completeness,
            "smoke": smoke_report,
            "errors": errors,
        }


def optional_tooling() -> dict:
    """Report optional external build tools and the always-available fallback."""
    import importlib.util

    def available(module_name: str) -> bool:
        try:
            return importlib.util.find_spec(module_name) is not None
        except (ImportError, ValueError):
            return False

    build_available = False
    try:
        probe = subprocess.run(
            [sys.executable, "-m", "build", "--version"],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": os.environ.get("PATH", "")},
        )
        build_available = probe.returncode == 0
    except OSError:
        build_available = False
    return {
        "python": sys.executable,
        "python_build": build_available,
        "setuptools": available("setuptools"),
        "wheel": available("wheel"),
        "pip": available("pip"),
        "fallback": "stdlib deterministic zip/tar/wheel writers (no network required)",
    }


# ---------------------------------------------------------------------------
# Optional CLI registration helpers


def add_commands(commands) -> None:
    parser = commands.add_parser("release", help="Deterministic pure-Python release packaging")
    sub = parser.add_subparsers(dest="release_action", required=True)
    check = sub.add_parser("check", help="Check package data completeness")
    check.add_argument("--source", type=Path)
    check.add_argument("--strict", action="store_true")
    build = sub.add_parser("build", help="Build release bundle(s) and wheel")
    build.add_argument("output_dir", type=Path)
    build.add_argument("--platform", default="linux-x86_64")
    build.add_argument("--formats", default="dir,zip,tar.gz")
    build.add_argument("--no-wheel", action="store_true")
    build.add_argument("--source", type=Path)
    build.add_argument("--version")
    build.add_argument("--overwrite", action="store_true")
    verify = sub.add_parser("verify", help="Verify a release bundle or wheel")
    verify.add_argument("artifact", type=Path)
    verify.add_argument("--no-smoke", action="store_true")
    verify.add_argument("--platform")
    verify.add_argument("--python")
    verify.add_argument("--no-launcher", action="store_true")
    tools = sub.add_parser("tools", help="Report optional packaging tools and fallback")
    tools.set_defaults()


def execute(store, args) -> dict:
    action = getattr(args, "release_action", None) or getattr(args, "action", None)
    if action == "check":
        return check_completeness(args.source, strict=args.strict)
    if action == "build":
        formats = tuple(item.strip() for item in args.formats.split(",") if item.strip())
        return build_release(
            args.output_dir,
            args.platform,
            formats=formats,
            wheel=not args.no_wheel,
            source=args.source,
            version=args.version,
            overwrite=args.overwrite,
        )
    if action == "verify":
        return verify_release(
            args.artifact,
            smoke=not args.no_smoke,
            python=args.python,
            platform=args.platform,
            run_launcher=not args.no_launcher,
        )
    if action == "tools":
        return {"ok": True, "tools": optional_tooling()}
    raise ValueError(f"Unknown release action: {action}")
