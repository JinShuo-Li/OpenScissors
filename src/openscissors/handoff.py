"""Portable handoff manifests, offline preflight, relink and handoff packages.

A handoff manifest describes everything a saved cut needs outside the engine:
media, source art, fonts, LUTs, compositions, components, sound banks, frozen
audio, external tools and exact engine versions. Every dependency receives an
explicit policy: ``include`` copies it into the package, ``reference`` records
only its portable identity and checksum, and ``freeze`` stores an immutable
content-addressed artifact (for sound banks that is a playable freeze, either
supplied as ``frozen_path`` or produced by ``freeze_provider``). Paths stored in
a manifest or package are portable relative/logical paths: absolute local paths
are refused so a handoff never discloses the sender's directory layout.

The package is a deterministic directory or zip/tar/tar.gz archive containing
``handoff.json``, a rewritten ``project.osc.json``, ``selection.json``,
dependency bytes under ``dependencies/``, an optional redistributable preview,
preserved ``NOTICE.txt`` license notices, one rebuild recipe (``rebuild.json`` +
``rebuild.sh``), ``files`` checksums and ``checksums.sha256``. Offline preflight
and checksum-aware relink work from the manifest alone or from a package.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from fractions import Fraction
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path
from typing import Any

from .delivery import (
    SELECTION_FORMAT,
    _archive_format_for,
    _asset_resource_paths,
    _copy_file,
    _normalize_mappings,
    _relink_path_value,
    _rewrite_project_resources,
    _safe_suffix,
    _selection_payload,
    _update,
    _write_document,
    extract_archive,
    json_text,
    resolve_within,
    safe_relative_path,
    sha256_bytes,
    sha256_file,
    write_archive,
)
from .effects import Grade, Picture
from .model import Project
from .sound import Mix
from .store import Document, Store
from .timing import FrameRange

HANDOFF_FORMAT = "openscissors.handoff/1"
PREFLIGHT_FORMAT = "openscissors.handoff-preflight/1"
RELINK_FORMAT = "openscissors.handoff-relink/1"
VERIFY_FORMAT = "openscissors.handoff-verify/1"
REBUILD_FORMAT = "openscissors.rebuild-recipe/1"
NOTICE_FORMAT = "openscissors.license-notices/1"
AUDIT_FORMAT = "openscissors.exchange-audit/1"

POLICIES = ("include", "reference", "freeze")
DEFAULT_TOOLS_REQUIRED = ("ffmpeg", "ffprobe")
TOOL_COMMANDS = {
    "ffmpeg": ["-version"],
    "ffprobe": ["-version"],
    "node": ["--version"],
    "npm": ["--version"],
    "bwrap": ["--version"],
    "unshare": ["--version"],
    "fluidsynth": ["--version"],
    "sfizz": ["--version"],
}
_HEAVY_DIRS = {
    "node_modules",
    ".git",
    "__pycache__",
    ".osc",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "__MACOSX",
}
_SAFE_SLUG = re.compile(r"[^A-Za-z0-9._-]+")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_BUILT_IN_EFFECTS = (
    "cards",
    "captions",
    "mix",
    "picture.grade",
    "picture.keys",
    "picture.lut",
    "picture.mask",
    "retime",
    "solids",
    "transitions",
)
_PATHLIKE_META = ("path", "file", "dir", "directory")
_KNOWN_KINDS = {
    "media",
    "source_art",
    "font",
    "lut",
    "proxy",
    "composition",
    "embedded_asset",
    "component",
    "sound_bank",
    "frozen_audio",
    "external",
    "tool",
}
_RESERVED_EXTRA_KEYS = {
    "id",
    "kind",
    "path",
    "label",
    "policy",
    "license",
    "redistributable",
    "required",
    "directory",
    "exclude",
    "frozen_path",
    "sha256",
    "expected_sha256",
    "requires_tools",
    "owners",
    "notes",
}


# ---------------------------------------------------------------------------
# Deterministic JSON, finite-number checks and portable-path guards


def _reject_constant(value: str):
    raise ValueError(f"Non-finite JSON constant is not allowed: {value}")


def loads_strict(text: str) -> Any:
    """Parse JSON while rejecting NaN and Infinity constants."""
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc
    validate_finite(value)
    return value


def validate_finite(value: Any, path: str = "value") -> None:
    """Reject non-finite floats anywhere in a JSON-like value."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite value at {path}")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"Non-string key at {path}")
            validate_finite(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            validate_finite(item, f"{path}[{index}]")


def _read_json(path: Path) -> Any:
    return loads_strict(Path(path).read_text(encoding="utf8"))


def _is_absolute_like(value: str) -> bool:
    return (
        value.startswith("/")
        or value.startswith("\\")
        or bool(_DRIVE_RE.match(value))
        or value.startswith("//")
    )


def _slug(value: str, fallback: str = "dependency") -> str:
    cleaned = _SAFE_SLUG.sub("_", str(value)).strip("._-")
    return cleaned or fallback


def _safe_basename(name: str) -> str:
    value = re.sub(r'[\x00-\x1f<>:"|?*\\/]', "_", str(name))
    if value in ("", ".", ".."):
        return "file"
    return value


def _path_record(path: Path, relative: str) -> dict:
    return {
        "path": relative,
        "size": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(text.encode("utf8"))
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if mode is not None and os.name == "posix":
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_new_text(path: Path, text: str, *, overwrite: bool = False) -> None:
    path = Path(path)
    if path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {path}")
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"Output is a directory: {path}")
    _atomic_write_text(path, text)


def _digest_file(path: Path) -> tuple[str, int]:
    return sha256_file(path), path.stat().st_size


def _scan_directory(directory: Path, *, exclude: tuple[str, ...] = ()) -> dict:
    directory = Path(directory)
    excluded = set(_HEAVY_DIRS) | set(exclude)
    files: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        kept = []
        for name in sorted(dirnames):
            candidate = Path(dirpath) / name
            if name in excluded or candidate.is_symlink():
                continue
            kept.append(name)
        dirnames[:] = kept
        for filename in sorted(filenames):
            candidate = Path(dirpath) / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            relative = candidate.relative_to(directory).as_posix()
            files.append(
                {
                    "path": relative,
                    "size": candidate.stat().st_size,
                    "sha256": sha256_file(candidate),
                }
            )
    files.sort(key=lambda item: item["path"])
    digest = hashlib.sha256()
    total = 0
    for item in files:
        digest.update(item["path"].encode("utf8"))
        digest.update(b"\0")
        digest.update(item["sha256"].encode("ascii"))
        digest.update(b"\n")
        total += item["size"]
    return {"sha256": digest.hexdigest(), "size": total, "files": files}


def _digest_directory_files(files: list[dict]) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    for item in sorted(files, key=lambda entry: entry["path"]):
        digest.update(item["path"].encode("utf8"))
        digest.update(b"\0")
        digest.update(item["sha256"].encode("ascii"))
        digest.update(b"\n")
        total += item["size"]
    return digest.hexdigest(), total


def _portable_path(location: Path, root: Path, dep_id: str, kind: str) -> tuple[str, bool]:
    try:
        relative = location.relative_to(root)
        return relative.as_posix(), False
    except ValueError:
        return (
            f"external/{_slug(dep_id, kind)}/{_safe_basename(location.name)}",
            True,
        )


def _resolved(value: str, root: Path) -> Path:
    raw = Path(value)
    if not raw.is_absolute():
        raw = root / raw
    return raw.resolve(strict=False)


# ---------------------------------------------------------------------------
# Engine and tool discovery


def _distribution_version(name: str) -> str | None:
    try:
        return _dist_version(name)
    except PackageNotFoundError:
        return None


def engine_info() -> dict:
    """Return exact engine/library versions without host identifiers."""
    openscissors = _distribution_version("openscissors") or "0.1.0.dev0"
    return {
        "openscissors": openscissors,
        "project_schema": 1,
        "handoff_schema": 1,
        "python": platform.python_version(),
        "pydantic": _distribution_version("pydantic"),
        "av": _distribution_version("av"),
        "numpy": _distribution_version("numpy"),
        "pillow": _distribution_version("pillow"),
    }


def _probe_tool(name: str, *, timeout: float = 5.0) -> dict:
    executable = shutil.which(name)
    if not executable:
        return {"name": name, "found": False, "version": None}
    try:
        completed = subprocess.run(
            [executable, *TOOL_COMMANDS.get(name, ["--version"])],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            encoding="utf8",
            errors="replace",
        )
        output = (completed.stdout or "").strip() or (completed.stderr or "").strip()
        first = output.splitlines()[0].strip() if output else None
    except (OSError, subprocess.SubprocessError):
        first = None
    return {"name": name, "found": True, "version": first}


def detect_tools(
    required: tuple[str, ...] = DEFAULT_TOOLS_REQUIRED,
    *,
    extra_required: tuple[str, ...] = (),
) -> list[dict]:
    """Probe external tools locally. Executable paths are never recorded."""
    required_set = set(required) | set(extra_required)
    names = sorted(set(TOOL_COMMANDS) | required_set)
    tools = []
    for name in names:
        entry = _probe_tool(name)
        entry["required"] = name in required_set
        tools.append(entry)
    return tools


# ---------------------------------------------------------------------------
# License normalization and preservation


def _normalize_license(value: Any, *, root: Path | None = None, label: str = "license") -> dict | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{label} must not be empty")
        return {"id": None, "name": text, "text": None, "redistributable": None}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a string or object")
    text = value.get("text")
    if value.get("file") is not None:
        raw = Path(str(value["file"]))
        if not raw.is_absolute() and root is not None:
            raw = root / raw
        try:
            text = raw.read_text(encoding="utf8")
        except OSError as exc:
            raise ValueError(f"Unable to read {label} file: {raw.name}") from exc
    notice_extra = value.get("notice")
    if notice_extra not in (None, ""):
        if not isinstance(notice_extra, str):
            raise ValueError(f"{label} notice must be a string")
        text = f"{text.rstrip()}\n\n{notice_extra.strip()}" if text else notice_extra
    name = value.get("name") or value.get("title") or value.get("id")
    license_id = value.get("id")
    redistributable = value.get("redistributable")
    if redistributable is not None and not isinstance(redistributable, bool):
        raise ValueError(f"{label} redistributable must be boolean or null")
    if license_id is not None and not isinstance(license_id, str):
        raise ValueError(f"{label} id must be a string")
    if text is not None and not isinstance(text, str):
        raise ValueError(f"{label} text must be a string")
    if name is not None and not isinstance(name, str):
        raise ValueError(f"{label} name must be a string")
    if not name and not text:
        raise ValueError(f"{label} requires id, name or text")
    return {
        "id": license_id,
        "name": name,
        "text": text,
        "redistributable": redistributable,
    }


def _license_key(spec: dict) -> str:
    return json.dumps(
        [spec.get("id"), spec.get("name"), spec.get("text"), spec.get("redistributable")],
        ensure_ascii=False,
        sort_keys=True,
    )


def _finalize_licenses(
    raw_deps: list[dict],
    standalone: list[tuple[dict, list[str]]],
) -> dict:
    buckets: dict[str, dict] = {}
    for dep in raw_deps:
        spec = dep.get("license")
        if not spec:
            continue
        bucket = buckets.setdefault(_license_key(spec), {"spec": spec, "dependencies": set()})
        bucket["dependencies"].add(dep["id"])
    for spec, attached in standalone:
        bucket = buckets.setdefault(_license_key(spec), {"spec": spec, "dependencies": set()})
        bucket["dependencies"].update(attached)
    ordered = sorted(
        buckets.items(),
        key=lambda item: (
            item[1]["spec"].get("id") or _slug(item[1]["spec"].get("name") or "license", "license"),
            item[0],
        ),
    )
    used: set[str] = set()
    notices = []
    by_key: dict[str, dict] = {}
    for key, bucket in ordered:
        spec = bucket["spec"]
        base = spec.get("id") or _slug(spec.get("name") or "license", "license")
        notice_id = base
        if notice_id in used:
            notice_id = f"{base}-{hashlib.sha256(key.encode('utf8')).hexdigest()[:8]}"
            counter = 2
            while notice_id in used:
                notice_id = (
                    f"{base}-{hashlib.sha256(key.encode('utf8')).hexdigest()[:8]}-{counter}"
                )
                counter += 1
        used.add(notice_id)
        notice = {
            "id": notice_id,
            "name": spec.get("name"),
            "text": spec.get("text"),
            "redistributable": spec.get("redistributable"),
            "dependencies": sorted(bucket["dependencies"]),
        }
        notices.append(notice)
        by_key[key] = notice
    for dep in raw_deps:
        spec = dep.get("license")
        if not spec:
            dep["license"] = None
            continue
        notice = by_key[_license_key(spec)]
        dep["license"] = {
            "id": notice["id"],
            "name": notice["name"],
            "redistributable": notice["redistributable"],
        }
    notices.sort(key=lambda item: item["id"])
    return {"format": NOTICE_FORMAT, "count": len(notices), "notices": notices}


def notice_text(name: str | None, revision: int, licenses: dict) -> str:
    """Render the deterministic NOTICE.txt text preserving verbatim license notices."""
    label = name or "OpenScissors project"
    lines = [
        "OpenScissors handoff notice",
        f"Project: {label} (revision {revision})",
        "",
        "This file preserves the license notices for dependencies distributed with",
        "this handoff. License texts are reproduced verbatim below.",
    ]
    notices = licenses.get("notices", [])
    if not notices:
        lines.extend(
            [
                "",
                "No third-party license notices were supplied for this handoff.",
                "Bundled dependencies remain subject to their original licenses.",
            ]
        )
    for notice in notices:
        lines.extend(["", "=" * 78])
        title = notice["id"]
        if notice.get("name") and notice.get("name") != notice["id"]:
            title = f"{title} — {notice['name']}"
        lines.append(title)
        redistributable = notice.get("redistributable")
        permission = (
            "unspecified"
            if redistributable is None
            else ("yes" if redistributable else "no")
        )
        lines.append(f"Redistributable: {permission}")
        attached = notice.get("dependencies") or []
        lines.append(f"Used by: {', '.join(attached) if attached else 'package'}")
        lines.append("-" * 78)
        text = notice.get("text")
        if text:
            lines.extend(text.splitlines())
        else:
            lines.append("(No license text supplied.)")
    lines.extend(["", "=" * 78])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Dependency planning


def _component_packages(root: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    directories = [
        (Path(__file__).with_name("packages"), "bundled"),
        (root / ".osc" / "components", "local"),
    ]
    for base, origin in directories:
        if not base.is_dir():
            continue
        for manifest_path in sorted(base.rglob("component.toml")):
            try:
                data = tomllib.loads(manifest_path.read_text(encoding="utf8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            component_id = data.get("id")
            if not isinstance(component_id, str) or not component_id:
                continue
            found[component_id] = {
                "directory": manifest_path.parent.resolve(),
                "version": str(data.get("version", "0.0.0")),
                "title": data.get("title"),
                "origin": origin,
            }
    return found


def _new_raw_dep(
    *,
    dep_id: str,
    kind: str,
    label: str,
    owners: tuple[str, ...] | list[str] = (),
    origin: str = "project",
    embedded: bool = False,
    required: bool = True,
    location: Path | None = None,
    path: str | None = None,
    outside_root: bool = False,
    directory: bool = False,
    metadata: dict | None = None,
    license_spec: dict | None = None,
    redistributable: bool | None = None,
    declared_policy: str | None = None,
    frozen_path: Path | None = None,
    exclude: tuple[str, ...] = (),
    expected_sha256: str | None = None,
) -> dict:
    online = True
    sha256 = None
    size = None
    files = None
    if not embedded:
        if location is None:
            online = False
            files = [] if directory else None
        elif directory or location.is_dir():
            if location.is_dir():
                scan = _scan_directory(location, exclude=exclude)
                online = True
                sha256 = scan["sha256"]
                size = scan["size"]
                files = scan["files"]
            else:
                online = False
                files = []
        elif location.is_file():
            online = True
            sha256, size = _digest_file(location)
            files = None
        else:
            online = False
            files = None
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
            raise ValueError(f"Expected SHA-256 for {dep_id} must be 64 hex characters")
        if online and sha256 != expected_sha256:
            raise ValueError(f"Checksum mismatch for dependency {dep_id}")
    if declared_policy is not None and declared_policy not in POLICIES:
        raise ValueError(f"Unknown policy {declared_policy!r} for dependency {dep_id}")
    return {
        "id": dep_id,
        "kind": kind,
        "label": label,
        "owners": sorted(set(owners)),
        "origin": origin,
        "embedded": bool(embedded),
        "required": bool(required),
        "path": path,
        "outside_root": bool(outside_root),
        "online": bool(online),
        "sha256": sha256,
        "size": size,
        "files": files,
        "metadata": dict(metadata or {}),
        "license": license_spec,
        "redistributable": redistributable,
        "declared_policy": declared_policy,
        "_location": location,
        "_frozen_path": frozen_path,
        "_exclude": tuple(exclude),
    }


def _plan_dependencies(
    project: Project,
    root: Path,
    *,
    policies: dict[str, str] | None = None,
    default_policy: str = "include",
    extra_dependencies: tuple[dict, ...] | list[dict] = (),
    licenses: Any = None,
    allow_missing: bool = False,
    allow_non_redistributable: bool = False,
    freeze_provider=None,
    verify_sources: bool = True,
) -> dict:
    if default_policy not in POLICIES:
        raise ValueError("default_policy must be include, reference or freeze")
    policies = dict(policies or {})
    for key, value in policies.items():
        if not isinstance(key, str) or not key:
            raise ValueError("Policy keys must be dependency IDs or kinds")
        if value not in POLICIES:
            raise ValueError(
                f"Unknown policy {value!r} for {key!r}; use include, reference or freeze"
            )
    warnings: list[dict] = []
    raw_deps: list[dict] = []
    seen: set[str] = set()

    def add(dep: dict) -> dict:
        if dep["id"] in seen:
            raise ValueError(f"Duplicate dependency ID: {dep['id']}")
        seen.add(dep["id"])
        raw_deps.append(dep)
        return dep

    # Media, source art, proxies and compositions referenced by assets.
    for asset in project.assets:
        embedded = asset.kind in ("solid", "card")
        if embedded:
            add(
                _new_raw_dep(
                    dep_id=f"embedded:{asset.id}",
                    kind="embedded_asset",
                    label=f"Embedded {asset.kind} asset {asset.id}",
                    owners=(f"asset:{asset.id}",),
                    origin="project",
                    embedded=True,
                )
            )
            continue
        location = _resolved(asset.path, root)
        portable, outside = _portable_path(location, root, asset.id, asset.kind)
        kind = "source_art" if asset.kind == "image" else "media"
        dep = add(
            _new_raw_dep(
                dep_id=f"asset:{asset.id}",
                kind=kind,
                label=f"Asset {asset.id} ({asset.kind})",
                owners=(f"asset:{asset.id}",),
                location=location,
                path=portable,
                outside_root=outside,
            )
        )
        if (
            verify_sources
            and dep["online"]
            and asset.info.fingerprint
            and dep["sha256"] != asset.info.fingerprint
        ):
            raise ValueError(
                f"Source fingerprint mismatch for asset {asset.id}: "
                f"expected {asset.info.fingerprint}, observed {dep['sha256']}"
            )
        if asset.proxy:
            proxy_location = _resolved(asset.proxy, root)
            proxy_portable, proxy_outside = _portable_path(
                proxy_location, root, f"{asset.id}-proxy", "proxy"
            )
            add(
                _new_raw_dep(
                    dep_id=f"proxy:{asset.id}",
                    kind="proxy",
                    label=f"Proxy for {asset.id}",
                    owners=(f"proxy:{asset.id}",),
                    location=proxy_location,
                    path=proxy_portable,
                    outside_root=proxy_outside,
                    required=False,
                )
            )
        if asset.motion:
            motion_location = _resolved(asset.motion.directory, root)
            motion_portable, motion_outside = _portable_path(
                motion_location, root, f"{asset.id}-composition", "composition"
            )
            add(
                _new_raw_dep(
                    dep_id=f"composition:{asset.id}",
                    kind="composition",
                    label=f"Composition for {asset.id}",
                    owners=(f"composition:{asset.id}",),
                    location=motion_location,
                    path=motion_portable,
                    outside_root=motion_outside,
                    directory=True,
                    required=False,
                    metadata={
                        "entry": asset.motion.entry,
                        "composition": asset.motion.composition,
                        "props_json": asset.motion.props_json,
                        "opaque": asset.motion.opaque,
                    },
                )
            )

    # Fonts and LUTs shared by owners resolve to one dependency per file.
    resource_by_resolved: dict[tuple[str, str], dict] = {}
    for entry in _asset_resource_paths(project, root):
        kind = entry["kind"]
        location = Path(entry["resolved"]).resolve(strict=False)
        key = (kind, str(location))
        existing = resource_by_resolved.get(key)
        if existing is not None:
            if entry["owner"] not in existing["owners"]:
                existing["owners"] = sorted({*existing["owners"], entry["owner"]})
            continue
        portable, outside = _portable_path(location, root, entry["owner"], kind)
        dep_id = f"{kind}:{portable}"
        if dep_id in seen:
            portable = f"external/{_slug(entry['owner'], kind)}/{_safe_basename(location.name)}"
            dep_id = f"{kind}:{portable}"
        dep = add(
            _new_raw_dep(
                dep_id=dep_id,
                kind=kind,
                label=f"{kind.upper()} {_safe_basename(location.name)}",
                owners=(entry["owner"],),
                location=location,
                path=portable,
                outside_root=outside,
            )
        )
        resource_by_resolved[key] = dep

    # Components: bundled packages need no external bytes; local packages are
    # carried as a directory so the engine discovers them after installation.
    component_packages = _component_packages(root)
    component_instances: dict[str, list[str]] = {}
    for instance in project.components:
        info = component_packages.get(instance.component)
        version = info["version"] if info else instance.version
        dep_id = f"component:{instance.component}@{version}"
        component_instances.setdefault(dep_id, []).append(instance.id)
        if any(dep["id"] == dep_id for dep in raw_deps):
            continue
        if info is None:
            add(
                _new_raw_dep(
                    dep_id=dep_id,
                    kind="component",
                    label=f"Component {instance.component} {version}",
                    origin="project",
                    embedded=True,
                    metadata={
                        "component": instance.component,
                        "version": version,
                        "origin": "unknown",
                        "available": False,
                    },
                )
            )
            warnings.append(
                {
                    "code": "component_unavailable",
                    "dependency": dep_id,
                    "message": f"Component {instance.component} {version} is not installed",
                }
            )
        elif info["origin"] == "bundled":
            add(
                _new_raw_dep(
                    dep_id=dep_id,
                    kind="component",
                    label=f"Component {instance.component} {version}",
                    origin="project",
                    embedded=True,
                    metadata={
                        "component": instance.component,
                        "version": version,
                        "title": info.get("title"),
                        "origin": "bundled",
                    },
                )
            )
        else:
            location = info["directory"]
            try:
                portable = location.relative_to(root).as_posix()
                outside = False
            except ValueError:
                portable = f"external/{_slug(dep_id, 'component')}/{_safe_basename(location.name)}"
                outside = True
            add(
                _new_raw_dep(
                    dep_id=dep_id,
                    kind="component",
                    label=f"Local component {instance.component} {version}",
                    origin="project",
                    location=location,
                    path=portable,
                    outside_root=outside,
                    directory=True,
                    metadata={
                        "component": instance.component,
                        "version": version,
                        "title": info.get("title"),
                        "origin": "local",
                        "instances": [],
                    },
                )
            )
    for dep in raw_deps:
        if dep["kind"] == "component":
            instances = sorted(component_instances.get(dep["id"], []))
            dep["metadata"]["instances"] = instances

    # Extra caller-declared dependencies (sound banks, frozen audio, external
    # media, tools, etc.).
    extra_required_tools: set[str] = set()
    for index, spec in enumerate(extra_dependencies):
        if not isinstance(spec, dict):
            raise ValueError(f"Extra dependency #{index} must be an object")
        dep_id = spec.get("id")
        kind = spec.get("kind")
        if not isinstance(dep_id, str) or not dep_id:
            raise ValueError(f"Extra dependency #{index} requires a non-empty id")
        if not isinstance(kind, str) or not _KIND_RE.match(kind):
            raise ValueError(f"Extra dependency {dep_id} has an invalid kind")
        if dep_id in seen:
            raise ValueError(f"Duplicate dependency ID: {dep_id}")
        if "path" not in spec:
            raise ValueError(f"Extra dependency {dep_id} requires a path")
        raw_path = Path(str(spec["path"]))
        location = raw_path if raw_path.is_absolute() else (root / raw_path)
        location = location.resolve(strict=False)
        portable, outside = _portable_path(location, root, dep_id, kind)
        metadata: dict[str, Any] = {}
        for key, value in spec.items():
            if key in _RESERVED_EXTRA_KEYS or key == "metadata":
                continue
            metadata[key] = value
        if isinstance(spec.get("metadata"), dict):
            metadata.update(spec["metadata"])
        validate_finite(metadata, f"dependency {dep_id} metadata")
        for key, value in metadata.items():
            if (
                isinstance(value, str)
                and key.lower().endswith(_PATHLIKE_META)
                and _is_absolute_like(value)
            ):
                raise ValueError(
                    f"Metadata for dependency {dep_id} would disclose a local path ({key})"
                )
        license_spec = _normalize_license(
            spec.get("license"), root=root, label=f"license for {dep_id}"
        )
        redistributable = spec.get("redistributable")
        if redistributable is not None and not isinstance(redistributable, bool):
            raise ValueError(f"redistributable for {dep_id} must be boolean or null")
        frozen_path = None
        if spec.get("frozen_path") is not None:
            raw_frozen = Path(str(spec["frozen_path"]))
            frozen_path = (
                raw_frozen if raw_frozen.is_absolute() else root / raw_frozen
            ).resolve(strict=False)
        exclude = spec.get("exclude") or ()
        if not isinstance(exclude, (list, tuple)) or not all(
            isinstance(item, str) for item in exclude
        ):
            raise ValueError(f"exclude for {dep_id} must be a list of directory names")
        tools_for_dep = metadata.get("requires_tools") or []
        if not isinstance(tools_for_dep, (list, tuple)) or not all(
            isinstance(item, str) and item for item in tools_for_dep
        ):
            raise ValueError(f"requires_tools for {dep_id} must be a list of tool names")
        extra_required_tools.update(tools_for_dep)
        directory = bool(spec.get("directory")) or str(spec["path"]).endswith(("/", os.sep))
        if location.is_dir():
            directory = True
        expected = spec.get("expected_sha256") or spec.get("sha256")
        if expected is not None and not isinstance(expected, str):
            raise ValueError(f"sha256 for {dep_id} must be a hex string")
        owners = spec.get("owners") or ()
        if not isinstance(owners, (list, tuple)) or not all(isinstance(o, str) for o in owners):
            raise ValueError(f"owners for {dep_id} must be a list of owner keys")
        add(
            _new_raw_dep(
                dep_id=dep_id,
                kind=kind,
                label=str(spec.get("label") or dep_id),
                owners=tuple(owners),
                origin="dependency",
                required=bool(spec.get("required", True)),
                location=location,
                path=portable,
                outside_root=outside,
                directory=directory,
                metadata=metadata,
                license_spec=license_spec,
                redistributable=redistributable,
                declared_policy=spec.get("policy"),
                frozen_path=frozen_path,
                exclude=tuple(exclude),
                expected_sha256=expected,
            )
        )

    # Validate policy keys against actual dependency IDs and kinds.
    kinds = {dep["kind"] for dep in raw_deps} | _KNOWN_KINDS
    ids = {dep["id"] for dep in raw_deps}
    for key in policies:
        if key not in ids and key not in kinds and key != "default":
            raise ValueError(f"Policy refers to unknown dependency or kind: {key}")

    # Attach license mapping or standalone list.
    standalone: list[tuple[dict, list[str]]] = []
    if licenses is not None:
        if isinstance(licenses, dict):
            by_id = {dep["id"]: dep for dep in raw_deps}
            for key, spec in licenses.items():
                if key not in by_id:
                    raise ValueError(f"licenses refers to unknown dependency: {key}")
                by_id[key]["license"] = _normalize_license(
                    spec, root=root, label=f"license for {key}"
                )
        elif isinstance(licenses, list):
            for index, item in enumerate(licenses):
                if not isinstance(item, dict):
                    raise ValueError(f"licenses entry #{index} must be an object")
                attached = item.get("dependencies") or item.get("depends_on") or []
                if not isinstance(attached, (list, tuple)) or not all(
                    isinstance(value, str) for value in attached
                ):
                    raise ValueError(
                        "license dependencies must be a list of dependency IDs"
                    )
                unknown = [value for value in attached if value not in ids]
                if unknown:
                    raise ValueError(
                        f"license refers to unknown dependencies: {', '.join(unknown)}"
                    )
                spec = {
                    key: value
                    for key, value in item.items()
                    if key not in ("dependencies", "depends_on")
                }
                normalized = _normalize_license(
                    spec, root=root, label=f"license entry #{index}"
                )
                assert normalized is not None
                standalone.append((normalized, list(attached)))
        else:
            raise ValueError("licenses must be a mapping or a list")

    licenses_doc = _finalize_licenses(raw_deps, standalone)

    sources: dict[str, Path | None] = {}
    locations: dict[str, Path | None] = {}
    clean_deps: list[dict] = []
    required_tools: set[str] = set(extra_required_tools)
    for dep in raw_deps:
        dep_id = dep["id"]
        locations[dep_id] = dep["_location"]
        if dep["embedded"]:
            policy = "include"
        else:
            policy = (
                policies.get(dep_id)
                or policies.get(dep["kind"])
                or policies.get("default")
                or dep.get("declared_policy")
                or default_policy
            )
        if policy not in POLICIES:
            raise ValueError(f"Unknown policy {policy!r} for dependency {dep_id}")
        redistributable = dep.get("redistributable")
        if redistributable is None and dep.get("license"):
            redistributable = dep["license"].get("redistributable")
        if redistributable is not None and not isinstance(redistributable, bool):
            raise ValueError(f"redistributable for {dep_id} must be boolean or null")
        if policy in ("include", "freeze") and redistributable is False:
            if not allow_non_redistributable:
                raise ValueError(
                    f"Dependency {dep_id} is marked non-redistributable; "
                    "choose policy 'reference' or allow_non_redistributable=True"
                )
            warnings.append(
                {
                    "code": "redistribution_override",
                    "dependency": dep_id,
                    "message": f"Dependency {dep_id} is bundled despite a non-redistributable license",
                }
            )
        frozen = policy == "freeze"
        source = dep["_location"]
        if frozen:
            frozen_path = dep["_frozen_path"]
            if frozen_path is not None:
                if frozen_path.exists():
                    source = frozen_path
                else:
                    source = None
            elif dep["kind"] == "sound_bank":
                if freeze_provider is None:
                    raise ValueError(
                        f"Freezing sound bank {dep_id} requires frozen_path or freeze_provider "
                        "(supply rendered frozen audio)"
                    )
                if dep["_location"] is not None and dep["_location"].exists():
                    produced = freeze_provider(
                        {
                            "id": dep_id,
                            "kind": dep["kind"],
                            "label": dep["label"],
                            "path": dep["path"],
                            "sha256": dep["sha256"],
                            "metadata": dict(dep["metadata"]),
                        },
                        dep["_location"],
                    )
                    if produced is None:
                        raise ValueError(
                            f"freeze_provider returned no path for dependency {dep_id}"
                        )
                    produced_path = Path(produced)
                    if not produced_path.is_absolute():
                        produced_path = root / produced_path
                    produced_path = produced_path.resolve(strict=False)
                    if not produced_path.exists():
                        raise FileNotFoundError(
                            f"freeze_provider did not produce frozen audio for {dep_id}"
                        )
                    source = produced_path
                else:
                    source = None
            # Otherwise a freeze snapshots the source file/directory bytes.

        online = dep["online"]
        if (
            not dep["embedded"]
            and policy in ("include", "freeze")
            and (source is None or not source.exists())
        ):
            if dep["required"] and not allow_missing:
                raise FileNotFoundError(
                    f"Missing dependency {dep_id} ({dep['kind']}): {dep['path']}"
                )
            warnings.append(
                {
                    "code": "missing_dependency",
                    "dependency": dep_id,
                    "message": f"Dependency {dep_id} is offline and was not bundled",
                }
            )
        elif not dep["embedded"] and policy == "reference" and not online:
            warnings.append(
                {
                    "code": "missing_reference",
                    "dependency": dep_id,
                    "message": f"Referenced dependency {dep_id} is offline at manifest creation",
                }
            )
        if dep["kind"] == "proxy" and not dep["online"]:
            warnings.append(
                {
                    "code": "proxy_missing",
                    "dependency": dep_id,
                    "message": f"Proxy for {dep_id.split(':', 1)[-1]} is missing",
                }
            )
        sources[dep_id] = source
        frozen_sha256 = None
        if frozen and source is not None and source.exists():
            if source.is_dir():
                scan = _scan_directory(source, exclude=dep["_exclude"])
                frozen_sha256 = scan["sha256"]
            else:
                frozen_sha256 = sha256_file(source)
        clean_deps.append(
            {
                "id": dep_id,
                "kind": dep["kind"],
                "label": dep["label"],
                "policy": policy,
                "required": dep["required"],
                "embedded": dep["embedded"],
                "online": online,
                "redistributable": redistributable,
                "license": dep.get("license"),
                "path": dep["path"],
                "bundle_path": None,
                "outside_root": dep["outside_root"],
                "sha256": dep["sha256"],
                "size": dep["size"],
                "files": dep["files"],
                "frozen": frozen,
                "frozen_sha256": frozen_sha256,
                "owners": dep["owners"],
                "origin": dep["origin"],
                "metadata": dep["metadata"],
                "redistribution_override": bool(
                    any(
                        item.get("code") == "redistribution_override"
                        and item.get("dependency") == dep_id
                        for item in warnings
                    )
                ),
            }
        )
    clean_deps.sort(key=lambda item: item["id"])
    return {
        "deps": clean_deps,
        "sources": sources,
        "locations": locations,
        "licenses": licenses_doc,
        "warnings": warnings,
        "required_tools": sorted(required_tools),
    }


# ---------------------------------------------------------------------------
# Manifest schema validation and assembly


def _manifest_string_items(value: Any, *, skip_key: str | None = None, path: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(value, str):
        items.append((path, value))
    elif isinstance(value, dict):
        for key, item in value.items():
            if skip_key is not None and key == skip_key:
                continue
            items.extend(
                _manifest_string_items(item, skip_key=skip_key, path=f"{path}.{key}")
            )
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            items.extend(
                _manifest_string_items(item, skip_key=skip_key, path=f"{path}[{index}]")
            )
    return items


def _validate_manifest(manifest: Any) -> dict:
    if not isinstance(manifest, dict):
        raise ValueError("Handoff manifest must be a JSON object")
    if manifest.get("format") != HANDOFF_FORMAT:
        raise ValueError("Unsupported handoff manifest format")
    validate_finite(manifest, "manifest")
    for key in (
        "format",
        "revision",
        "layout",
        "engine",
        "clock",
        "dependencies",
        "licenses",
        "effects",
        "preview",
        "project",
        "files",
    ):
        if key not in manifest:
            raise ValueError(f"Handoff manifest is missing {key}")
    if manifest["layout"] not in ("manifest", "bundle"):
        raise ValueError("Handoff manifest layout must be manifest or bundle")
    if not isinstance(manifest["engine"], dict) or not isinstance(
        manifest["engine"].get("openscissors"), str
    ):
        raise ValueError("Handoff manifest requires engine.openscissors")
    if not isinstance(manifest["clock"], dict) or "sequence" not in manifest["clock"]:
        raise ValueError("Handoff manifest requires a clock section")
    ids: set[str] = set()
    for dep in manifest["dependencies"]:
        if not isinstance(dep, dict):
            raise ValueError("Manifest dependencies must be objects")
        dep_id = dep.get("id")
        if not isinstance(dep_id, str) or not dep_id:
            raise ValueError("Dependency is missing an id")
        if dep_id in ids:
            raise ValueError(f"Duplicate dependency in manifest: {dep_id}")
        ids.add(dep_id)
        if dep.get("policy") not in POLICIES:
            raise ValueError(f"Dependency {dep_id} has an invalid policy")
        for key in ("path", "bundle_path"):
            value = dep.get(key)
            if value is not None:
                _validate_manifest_path(value, field=f"{dep_id}.{key}")
        sha = dep.get("sha256")
        if sha is not None and (not isinstance(sha, str) or len(sha) != 64):
            raise ValueError(f"Dependency {dep_id} has an invalid sha256")
        fsha = dep.get("frozen_sha256")
        if fsha is not None and (not isinstance(fsha, str) or len(fsha) != 64):
            raise ValueError(f"Dependency {dep_id} has an invalid frozen_sha256")
        if dep.get("files") is not None:
            if not isinstance(dep["files"], list):
                raise ValueError(f"Dependency {dep_id} files must be a list")
            for index, item in enumerate(dep["files"]):
                if not isinstance(item, dict) or "path" not in item:
                    raise ValueError(f"Dependency {dep_id} has an invalid file entry")
                _validate_manifest_path(
                    item["path"], field=f"{dep_id}.files[{index}].path"
                )
    licenses = manifest["licenses"]
    if not isinstance(licenses, dict) or licenses.get("format") != NOTICE_FORMAT:
        raise ValueError("Unsupported license notice format")
    for notice in licenses.get("notices", []):
        if not isinstance(notice, dict) or not isinstance(notice.get("id"), str):
            raise ValueError("License notice is missing an id")
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("Manifest files entries require a path")
        _validate_manifest_path(entry["path"], field="files.path")
        if not isinstance(entry.get("sha256"), str) or len(entry["sha256"]) != 64:
            raise ValueError(f"Invalid checksum for {entry['path']}")
    project = manifest["project"]
    if not isinstance(project, dict):
        raise ValueError("Manifest project must be an object")
    if project.get("file") is not None:
        _validate_manifest_path(project["file"], field="project.file")
    preview = manifest["preview"]
    if not isinstance(preview, dict):
        raise ValueError("Manifest preview must be an object")
    if preview.get("file") is not None:
        _validate_manifest_path(preview["file"], field="preview.file")
    rebuild = manifest.get("rebuild")
    if isinstance(rebuild, dict):
        for key in ("recipe", "script"):
            if rebuild.get(key) is not None:
                _validate_manifest_path(rebuild[key], field=f"rebuild.{key}")
    notice = manifest.get("notice")
    if isinstance(notice, dict) and notice.get("file") is not None:
        _validate_manifest_path(notice["file"], field="notice.file")
    return manifest


def _validate_manifest_path(value: Any, *, field: str) -> None:
    """Validate manifest path syntax; absolute values are reported as disclosure."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"Manifest field {field} must be a non-empty string")
    if _is_absolute_like(value):
        return
    safe_relative_path(value)


def _manifest_disclosures(manifest: dict) -> list[dict]:
    """Return any path-field values that would disclose local absolute paths."""
    found: list[dict] = []

    def check(field: str, value: Any) -> None:
        if isinstance(value, str) and value and _is_absolute_like(value):
            found.append({"field": field, "value": value})

    for dep in manifest.get("dependencies", []):
        check(f"dependencies[{dep.get('id')}].path", dep.get("path"))
        check(f"dependencies[{dep.get('id')}].bundle_path", dep.get("bundle_path"))
        for index, item in enumerate(dep.get("files") or []):
            if isinstance(item, dict):
                check(
                    f"dependencies[{dep.get('id')}].files[{index}].path",
                    item.get("path"),
                )
    check("project.file", manifest.get("project", {}).get("file"))
    check("preview.file", manifest.get("preview", {}).get("file"))
    rebuild = manifest.get("rebuild") or {}
    check("rebuild.recipe", rebuild.get("recipe"))
    check("rebuild.script", rebuild.get("script"))
    check("notice.file", (manifest.get("notice") or {}).get("file"))
    for entry in manifest.get("files", []):
        check("files.path", entry.get("path"))
    for path, value in _manifest_string_items(manifest, skip_key="text"):
        if path.endswith(".metadata") or ".metadata." in path:
            leaf = path.rsplit(".", 1)[-1].lower()
            if leaf.endswith(_PATHLIKE_META):
                check(path, value)
    return found


def _assert_manifest_portable(manifest: dict, root: Path | None = None) -> None:
    disclosures = _manifest_disclosures(manifest)
    if disclosures:
        raise ValueError(
            "Handoff manifest would disclose a local absolute path: "
            + ", ".join(item["field"] for item in disclosures[:5])
        )
    if root is not None:
        root_text = str(Path(root).resolve())
        if root_text not in ("", "/") and root_text in json_text(manifest):
            raise ValueError("Handoff manifest would disclose the project root path")


def _validate_window(window: FrameRange | None, sequence) -> None:
    if window is None:
        return
    if not isinstance(window, FrameRange):
        raise ValueError("Window must be a FrameRange")
    if window.start < 0 or window.end > sequence.duration_frames or window.end <= window.start:
        raise ValueError(
            f"Window [{window.start}, {window.end}) is outside sequence "
            f"[0, {sequence.duration_frames})"
        )


def _coerce_window(value, sequence) -> FrameRange | None:
    if value is None:
        return None
    if isinstance(value, FrameRange):
        window = value
    elif isinstance(value, dict):
        window = FrameRange.model_validate(value)
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        window = FrameRange(start=int(value[0]), end=int(value[1]))
    else:
        raise ValueError("Window must be a FrameRange or (start, end) frame pair")
    _validate_window(window, sequence)
    return window


def _default_preview_window(sequence) -> FrameRange:
    if sequence.duration_frames <= 0:
        raise ValueError("Sequence has no frames to preview")
    frames = min(sequence.duration_frames, max(1, math.ceil(Fraction(sequence.fps) * 2)))
    return FrameRange(start=0, end=frames)


def _effect_usage(project: Project) -> dict:
    used: set[str] = set()
    if any(asset.kind == "card" for asset in project.assets):
        used.add("cards")
    if any(asset.kind == "solid" for asset in project.assets):
        used.add("solids")
    sequence_ids = {sequence.id for sequence in project.sequences}
    picture_defaults = Picture().model_dump(mode="json")
    grade_defaults = Grade().model_dump(mode="json")
    mix_defaults = Mix().model_dump(mode="json")
    for sequence in project.sequences:
        if sequence.cues:
            used.add("captions")
        for track in sequence.tracks:
            for clip in track.clips:
                if clip.nested or clip.asset in sequence_ids:
                    used.add("nested_sequences")
                if clip.rate != 1 or clip.end_rate is not None:
                    used.add("retime")
                if clip.transition is not None:
                    used.add("transitions")
                if clip.picture.grade.lut:
                    used.add("picture.lut")
                picture_data = clip.picture.model_dump(mode="json")
                for key, value in picture_data.items():
                    if key == "grade":
                        continue
                    if value != picture_defaults.get(key) and value not in (None, [], {}):
                        used.add(f"picture.{key}")
                grade_data = clip.picture.grade.model_dump(mode="json")
                for key, value in grade_data.items():
                    if key == "lut":
                        continue
                    if value != grade_defaults.get(key) and value not in (None, [], {}):
                        used.add(f"grade.{key}")
                if clip.mix.model_dump(mode="json") != mix_defaults:
                    used.add("mix")
    return {
        "engine": "openscissors",
        "built_in": sorted(_BUILT_IN_EFFECTS),
        "used": sorted(used),
        "components": [
            {
                "instance": instance.id,
                "component": instance.component,
                "version": instance.version,
                "preset": instance.preset,
                "sequence": instance.sequence,
                "selection": instance.selection.model_dump(mode="json"),
            }
            for instance in project.components
        ],
    }


def _preview_permission(deps: list[dict], *, requested: bool) -> dict:
    if not requested:
        return {
            "permitted": False,
            "reason": "preview was not requested",
            "policy": "redistributable-only",
        }
    blockers: list[str] = []
    for dep in deps:
        if dep.get("embedded"):
            continue
        if dep.get("policy") == "reference":
            blockers.append(f"dependency {dep['id']} is reference-only")
        elif dep.get("redistributable") is False and dep.get("policy") != "reference":
            blockers.append(f"dependency {dep['id']} is not redistributable")
        elif dep.get("online") is False:
            blockers.append(f"dependency {dep['id']} is offline")
    if blockers:
        return {
            "permitted": False,
            "reason": "; ".join(blockers),
            "policy": "redistributable-only",
        }
    return {"permitted": True, "reason": None, "policy": "redistributable-only"}


def _preview_report(
    permission: dict,
    sequence,
    window: FrameRange | None,
    *,
    file: str | None = None,
    sha256: str | None = None,
    size: int | None = None,
) -> dict:
    return {
        "policy": permission["policy"],
        "permitted": permission["permitted"],
        "reason": permission["reason"],
        "file": file,
        "sha256": sha256,
        "size": size,
        "sequence": sequence.id,
        "window": window.model_dump() if window is not None else None,
        "frames": window.length if window is not None else None,
        "fps": str(sequence.fps),
        "width": sequence.width,
        "height": sequence.height,
    }


def _assemble_manifest(
    *,
    project: Project,
    sequence,
    selection: FrameRange | None,
    name: str | None,
    deps: list[dict],
    licenses: dict,
    layout: str,
    engine: dict,
    tools: list[dict],
    warnings: list[dict],
    preview: dict,
    project_entry: dict,
    rebuild: dict,
    notice: dict,
    files: list[dict],
) -> dict:
    manifest: dict[str, Any] = {
        "format": HANDOFF_FORMAT,
        "layout": layout,
        "revision": project.revision,
        "sequence": sequence.id,
        "clock": {
            "sequence": sequence.id,
            "fps": str(sequence.fps),
            "sample_rate": sequence.sample_rate,
            "width": sequence.width,
            "height": sequence.height,
            "duration_frames": sequence.duration_frames,
        },
        "selection": selection.model_dump() if selection is not None else None,
        "engine": engine,
        "tools": tools,
        "dependencies": sorted(deps, key=lambda item: item["id"]),
        "effects": _effect_usage(project),
        "licenses": licenses,
        "preview": preview,
        "project": project_entry,
        "rebuild": rebuild,
        "notice": notice,
        "files": sorted(files, key=lambda item: item["path"]),
        "warnings": warnings,
    }
    if name:
        manifest["name"] = name
    return manifest


def write_handoff_manifest(
    manifest: dict,
    output: Path | str,
    *,
    overwrite: bool = False,
) -> dict:
    """Write a validated manifest atomically without overwriting by default."""
    _validate_manifest(manifest)
    _assert_manifest_portable(manifest)
    output = Path(output)
    text = json_text(manifest)
    _write_new_text(output, text, overwrite=overwrite)
    return {
        "output": str(output),
        "format": HANDOFF_FORMAT,
        "sha256": sha256_bytes(text.encode("utf8")),
    }


def create_handoff_manifest(
    project: Project,
    root: Path | str,
    *,
    sequence: str = "main",
    selection: FrameRange | None = None,
    name: str | None = None,
    policies: dict[str, str] | None = None,
    default_policy: str = "include",
    dependencies: tuple[dict, ...] | list[dict] = (),
    licenses: Any = None,
    allow_missing: bool = False,
    allow_non_redistributable: bool = False,
    freeze_provider=None,
    verify_sources: bool = True,
    tools: list[dict] | None = None,
    output: Path | str | None = None,
    overwrite: bool = False,
) -> dict:
    """Build and optionally write a portable manifest for the current project."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Project root is not a directory: {root}")
    seq = project.sequence(sequence)
    _validate_window(selection, seq)
    plan = _plan_dependencies(
        project,
        root,
        policies=policies,
        default_policy=default_policy,
        extra_dependencies=dependencies,
        licenses=licenses,
        allow_missing=allow_missing,
        allow_non_redistributable=allow_non_redistributable,
        freeze_provider=freeze_provider,
        verify_sources=verify_sources,
    )
    if tools is None:
        tools = detect_tools(extra_required=tuple(plan["required_tools"]))
    permission = _preview_permission(plan["deps"], requested=True)
    preview = _preview_report(permission, seq, selection)
    rebuild = _rebuild_recipe(
        sequence=seq,
        selection=selection,
        engine=engine_info(),
        recipe_file=None,
        script_file=None,
    )
    manifest = _assemble_manifest(
        project=project,
        sequence=seq,
        selection=selection,
        name=name,
        deps=plan["deps"],
        licenses=plan["licenses"],
        layout="manifest",
        engine=engine_info(),
        tools=tools,
        warnings=plan["warnings"],
        preview=preview,
        project_entry={
            "file": None,
            "sha256": None,
            "size": None,
            "revision": project.revision,
            "schema_version": project.schema_version,
        },
        rebuild={
            "format": REBUILD_FORMAT,
            "recipe": None,
            "script": None,
            "steps": rebuild["steps"],
            "outputs": rebuild["outputs"],
        },
        notice={"file": None, "sha256": None, "size": None},
        files=[],
    )
    _validate_manifest(manifest)
    _assert_manifest_portable(manifest, root)
    if output is not None:
        write_handoff_manifest(manifest, output, overwrite=overwrite)
    return manifest


# ---------------------------------------------------------------------------
# Rebuild recipe


def _render_command(sequence, selection: FrameRange | None, output: str) -> list[str]:
    command = [
        "openscissors",
        "-p",
        "project.osc.json",
        "render",
        output,
        "--sequence",
        sequence.id,
    ]
    if selection is not None:
        command.extend(["--range", str(selection.start), str(selection.end)])
    return command


def _rebuild_recipe(
    *,
    sequence,
    selection: FrameRange | None,
    engine: dict,
    recipe_file: str | None,
    script_file: str | None,
) -> dict:
    frame_count = (
        selection.length if selection is not None else sequence.duration_frames
    )
    outputs = [
        {
            "path": "output.mp4",
            "sequence": sequence.id,
            "frames": frame_count,
            "fps": str(sequence.fps),
            "width": sequence.width,
            "height": sequence.height,
        }
    ]
    render_args = _render_command(sequence, selection, "output.mp4")
    steps = [
        {
            "id": "preflight",
            "description": "Verify bundled files and offline dependencies",
            "command": ["python", "-m", "openscissors.handoff", "preflight", "."],
        },
        {
            "id": "render",
            "description": "Render the handoff sequence with the installed CLI",
            "command": render_args,
        },
    ]
    recipe = {
        "format": REBUILD_FORMAT,
        "engine": engine,
        "sequence": sequence.id,
        "project": "project.osc.json",
        "selection": selection.model_dump() if selection is not None else None,
        "steps": steps,
        "outputs": outputs,
    }
    if recipe_file is not None:
        recipe["recipe_file"] = recipe_file
    if script_file is not None:
        recipe["script_file"] = script_file
    return recipe


def _rebuild_script(sequence, selection: FrameRange | None) -> str:
    render_args = _render_command(sequence, selection, "OUTPUT_PLACEHOLDER")
    quoted = " ".join(
        '"$OUTPUT"' if part == "OUTPUT_PLACEHOLDER" else shlex.quote(part)
        for part in render_args[1:]
    )
    lines = [
        "#!/bin/sh",
        "# Generated by OpenScissors: offline preflight followed by the handoff render.",
        "set -eu",
        'HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)',
        'cd "$HERE"',
        'PYTHON_BIN=${PYTHON:-python3}',
        'OPENSCISSORS_BIN=${OPENSCISSORS:-openscissors}',
        'OUTPUT=${1:-output.mp4}',
        '"$PYTHON_BIN" -m openscissors.handoff preflight .',
        f'"$OPENSCISSORS_BIN" {quoted}',
        'echo "Rendered $HERE/$OUTPUT"',
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Package creation


def _record_file(records: dict, bundle: Path, relative: str) -> dict:
    target = resolve_within(bundle, relative)
    record = _path_record(target, relative)
    records[relative] = record
    return record


def _write_bundle_text(
    bundle: Path,
    relative: str,
    text: str,
    records: dict,
    *,
    mode: int | None = None,
) -> dict:
    target = resolve_within(bundle, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf8")
    if mode is not None and os.name == "posix":
        os.chmod(target, mode)
    return _record_file(records, bundle, relative)


def _copy_tree_into(
    source: Path,
    bundle: Path,
    relative_root: str,
    files: list[dict],
    records: dict,
) -> None:
    for item in files:
        source_file = source / item["path"]
        target_rel = f"{relative_root}/{item['path']}"
        target = resolve_within(bundle, target_rel)
        _copy_file(source_file, target)
        _record_file(records, bundle, target_rel)


def _record_tree(bundle: Path, relative_root: str, records: dict) -> None:
    target_dir = resolve_within(bundle, relative_root)
    scan = _scan_directory(target_dir)
    for item in scan["files"]:
        _record_file(records, bundle, f"{relative_root}/{item['path']}")


def _bundle_files_records(
    root: Path,
    *,
    exclude: tuple[str, ...] = ("handoff.json", "checksums.sha256"),
) -> list[dict]:
    records = []
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Handoff bundle contains a non-regular file: {path.name}")
        relative = path.relative_to(root).as_posix()
        if relative in exclude:
            continue
        records.append(_path_record(path, relative))
    records.sort(key=lambda item: item["path"])
    return records


def _checksums_text(records: dict) -> str:
    return "".join(
        f"{entry['sha256']}  {relative}\n"
        for relative, entry in sorted(records.items())
    )


def _finalize_bundle_files(bundle: Path, manifest: dict) -> tuple[str, str]:
    manifest_text = json_text(manifest)
    handoff_path = bundle / "handoff.json"
    handoff_path.write_text(manifest_text, encoding="utf8")
    records = {entry["path"]: entry for entry in manifest["files"]}
    records["handoff.json"] = _path_record(handoff_path, "handoff.json")
    checksum_text = _checksums_text(records)
    (bundle / "checksums.sha256").write_text(checksum_text, encoding="utf8")
    return manifest_text, checksum_text


def _copy_source_to_bundle(
    source: Path,
    dep: dict,
    bundle: Path,
    records: dict,
) -> str:
    use_recorded_files = (
        dep.get("files") is not None
        and not (dep.get("frozen") and dep.get("frozen_sha256") not in (None, dep.get("sha256")))
    )
    if dep["kind"] == "component" and dep["metadata"].get("origin") == "local":
        relative = dep["path"]
        if not relative.startswith(".osc/components/"):
            relative = f".osc/components/{_slug(dep['id'], 'component')}"
        files = dep["files"] if use_recorded_files else _scan_directory(source)["files"]
        _copy_tree_into(source, bundle, relative, files, records)
        return relative
    if source.is_dir():
        scan = _scan_directory(source) if not use_recorded_files else None
        digest = scan["sha256"] if scan is not None else dep["sha256"]
        files = scan["files"] if scan is not None else dep["files"]
        relative_root = f"dependencies/trees/{digest[:2]}/{digest}"
        _copy_tree_into(source, bundle, relative_root, files, records)
        return relative_root
    digest = sha256_file(source)
    relative = f"dependencies/sha256/{digest[:2]}/{digest}{_safe_suffix(source)}"
    target = resolve_within(bundle, relative)
    _copy_file(source, target)
    _record_file(records, bundle, relative)
    return relative


def _rewrite_assets(
    project: Project,
    *,
    asset_paths: dict[str, str] | None = None,
    proxy_paths: dict[str, str] | None = None,
    motion_dirs: dict[str, str] | None = None,
    fingerprints: dict[str, str] | None = None,
) -> Project:
    asset_paths = asset_paths or {}
    proxy_paths = proxy_paths or {}
    motion_dirs = motion_dirs or {}
    fingerprints = fingerprints or {}
    assets = []
    changed = False
    for asset in project.assets:
        updates: dict[str, Any] = {}
        if asset.id in asset_paths and asset.kind not in ("solid", "card"):
            if asset_paths[asset.id] != asset.path:
                updates["path"] = asset_paths[asset.id]
        if asset.id in proxy_paths and asset.proxy:
            if proxy_paths[asset.id] != asset.proxy:
                updates["proxy"] = proxy_paths[asset.id]
        if asset.id in motion_dirs and asset.motion:
            if motion_dirs[asset.id] != asset.motion.directory:
                updates["motion"] = _update(asset.motion, directory=motion_dirs[asset.id])
        if asset.id in fingerprints:
            if asset.info.fingerprint != fingerprints[asset.id]:
                updates["info"] = _update(asset.info, fingerprint=fingerprints[asset.id])
        if updates:
            asset = _update(asset, **updates)
            changed = True
        assets.append(asset)
    if not changed:
        return project
    return _update(project, assets=tuple(assets))


def _apply_project_paths(
    project: Project,
    *,
    asset_paths: dict[str, str] | None = None,
    proxy_paths: dict[str, str] | None = None,
    motion_dirs: dict[str, str] | None = None,
    resource_paths: dict[str, str] | None = None,
    fingerprints: dict[str, str] | None = None,
) -> Project:
    updated = _rewrite_assets(
        project,
        asset_paths=asset_paths,
        proxy_paths=proxy_paths,
        motion_dirs=motion_dirs,
        fingerprints=fingerprints,
    )
    if resource_paths:
        updated = _rewrite_project_resources(updated, resource_paths)
    return updated


def _project_path_values(project: Project) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for asset in project.assets:
        if asset.kind not in ("solid", "card") and asset.path:
            values.append((f"asset:{asset.id}.path", asset.path))
        if asset.proxy:
            values.append((f"asset:{asset.id}.proxy", asset.proxy))
        if asset.motion:
            values.append((f"asset:{asset.id}.motion.directory", asset.motion.directory))
        if asset.card:
            for index, line in enumerate(asset.card.lines):
                if line.font_file:
                    values.append(
                        (f"asset:{asset.id}.card.line[{index}].font_file", line.font_file)
                    )
    for sequence in project.sequences:
        for style in sequence.styles:
            if style.font_file:
                values.append(
                    (f"sequence:{sequence.id}.style:{style.name}.font_file", style.font_file)
                )
        for track in sequence.tracks:
            for clip in track.clips:
                if clip.picture.grade.lut:
                    values.append(
                        (f"sequence:{sequence.id}.clip:{clip.id}.lut", clip.picture.grade.lut)
                    )
    return values


def _assert_project_portable(project: Project) -> None:
    for field, value in _project_path_values(project):
        if _is_absolute_like(value):
            raise ValueError(
                f"Project field {field} would disclose a local absolute path ({value})"
            )


def _assert_output_outside_root(output: Path, root: Path) -> None:
    """Refuse an output path that would delete the project root on overwrite."""
    resolved_root = Path(root).resolve()
    resolved_output = Path(output).resolve(strict=False)
    if resolved_output == resolved_root or resolved_root.is_relative_to(resolved_output):
        raise ValueError(
            "Output must not replace the project root or any ancestor directory "
            "that contains it"
        )


def _publish_directory(
    temp_dir: Path,
    output: Path,
    *,
    overwrite: bool,
    protected_root: Path | None = None,
) -> None:
    if protected_root is not None:
        _assert_output_outside_root(output, protected_root)
    if output.exists():
        if not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        if not output.is_dir():
            raise IsADirectoryError(f"Output is not a directory: {output}")
        backup_root = Path(tempfile.mkdtemp(prefix=".osc-handoff-backup-", dir=output.parent))
        backup = backup_root / "old"
        os.replace(output, backup)
        try:
            os.replace(temp_dir, output)
        except BaseException:
            os.replace(backup, output)
            backup_root.rmdir()
            raise
        shutil.rmtree(backup_root, ignore_errors=True)
    else:
        os.replace(temp_dir, output)


def _publish_file(
    temp_file: Path,
    output: Path,
    *,
    overwrite: bool,
    protected_root: Path | None = None,
) -> None:
    if protected_root is not None:
        _assert_output_outside_root(output, protected_root)
    if output.exists():
        if not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        if output.is_dir():
            raise IsADirectoryError(f"Output is a directory: {output}")
        backup_parent = Path(tempfile.mkdtemp(prefix=".osc-handoff-backup-", dir=output.parent))
        backup = backup_parent / "old"
        os.replace(output, backup)
        try:
            os.replace(temp_file, output)
        except BaseException:
            os.replace(backup, output)
            shutil.rmtree(backup_parent, ignore_errors=True)
            raise
        shutil.rmtree(backup_parent, ignore_errors=True)
    else:
        os.replace(temp_file, output)


def create_handoff_package(
    project: Project,
    root: Path | str,
    output: Path | str,
    *,
    sequence: str = "main",
    selection: FrameRange | None = None,
    name: str | None = None,
    policies: dict[str, str] | None = None,
    default_policy: str = "include",
    dependencies: tuple[dict, ...] | list[dict] = (),
    licenses: Any = None,
    preview: bool = True,
    preview_window: FrameRange | tuple[int, int] | dict | None = None,
    preview_renderer=None,
    allow_missing: bool = False,
    allow_non_redistributable: bool = False,
    freeze_provider=None,
    verify_sources: bool = True,
    tools: list[dict] | None = None,
    archive: str | None = None,
    overwrite: bool = False,
) -> dict:
    """Build a deterministic handoff package directory or archive."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Project root is not a directory: {root}")
    output = Path(output)
    _assert_output_outside_root(output, root)
    archive_format = _archive_format_for(output, archive)
    if output.exists():
        if not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        if archive_format is not None and output.is_dir():
            raise IsADirectoryError(f"Output is a directory: {output}")
        if archive_format is None and output.is_file():
            raise IsADirectoryError(f"Output is not a directory: {output}")
    seq = project.sequence(sequence)
    _validate_window(selection, seq)
    preview_window = _coerce_window(preview_window, seq)
    engine = engine_info()
    plan = _plan_dependencies(
        project,
        root,
        policies=policies,
        default_policy=default_policy,
        extra_dependencies=dependencies,
        licenses=licenses,
        allow_missing=allow_missing,
        allow_non_redistributable=allow_non_redistributable,
        freeze_provider=freeze_provider,
        verify_sources=verify_sources,
    )
    deps = [dict(dep) for dep in plan["deps"]]
    sources = plan["sources"]
    warnings = list(plan["warnings"])
    licenses_doc = plan["licenses"]
    if tools is None:
        tools = detect_tools(extra_required=tuple(plan["required_tools"]))
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".osc-handoff-", dir=output.parent))
    try:
        bundle = temp_dir
        records: dict[str, dict] = {}

        for dep in deps:
            dep_id = dep["id"]
            if dep["embedded"]:
                continue
            source = sources.get(dep_id)
            if dep["policy"] in ("include", "freeze"):
                if source is None or not source.exists():
                    dep["bundle_path"] = None
                    continue
                dep["bundle_path"] = _copy_source_to_bundle(source, dep, bundle, records)
                if dep["frozen"] and source.is_file():
                    copied_digest = sha256_file(bundle / dep["bundle_path"])
                    if dep["frozen_sha256"] is None:
                        dep["frozen_sha256"] = copied_digest
                    elif copied_digest != dep["frozen_sha256"]:
                        raise ValueError(
                            f"Frozen artifact checksum changed while copying {dep_id}"
                        )
                elif dep["frozen"] and source.is_dir() and dep["frozen_sha256"] is None:
                    dep["frozen_sha256"] = dep["sha256"]
                if dep["kind"] == "component" and dep["metadata"].get("origin") == "local":
                    pass

        asset_paths: dict[str, str] = {}
        proxy_paths: dict[str, str] = {}
        motion_dirs: dict[str, str] = {}
        resource_paths: dict[str, str] = {}
        for dep in deps:
            if dep["embedded"]:
                continue
            value = (
                dep["bundle_path"]
                if dep["policy"] in ("include", "freeze") and dep["bundle_path"]
                else dep["path"]
            )
            kind = dep["kind"]
            for owner in dep["owners"]:
                if kind in ("media", "source_art") and owner.startswith("asset:"):
                    asset_paths[owner.split(":", 1)[1]] = value
                elif kind == "proxy" and owner.startswith("proxy:"):
                    proxy_paths[owner.split(":", 1)[1]] = value
                elif kind == "composition" and owner.startswith("composition:"):
                    motion_dirs[owner.split(":", 1)[1]] = value
                elif kind in ("font", "lut"):
                    resource_paths[owner] = value
                elif kind in ("component", "sound_bank", "frozen_audio", "external"):
                    continue
                elif owner.startswith("asset:") and owner.count(":") == 1:
                    asset_paths[owner.split(":", 1)[1]] = value
                elif owner.startswith("proxy:"):
                    proxy_paths[owner.split(":", 1)[1]] = value
                else:
                    resource_paths[owner] = value
        rewritten = _apply_project_paths(
            project,
            asset_paths=asset_paths,
            proxy_paths=proxy_paths,
            motion_dirs=motion_dirs,
            resource_paths=resource_paths,
        )
        _assert_project_portable(rewritten)
        rewritten_seq = rewritten.sequence(sequence)
        _write_document(Document(current=rewritten), bundle / "project.osc.json")
        _record_file(records, bundle, "project.osc.json")

        selection_payload = _selection_payload(rewritten, rewritten_seq, selection)
        _write_bundle_text(bundle, "selection.json", json_text(selection_payload), records)

        text_notice = notice_text(name, rewritten.revision, licenses_doc)
        notice_record = _write_bundle_text(bundle, "NOTICE.txt", text_notice, records)

        permission = _preview_permission(deps, requested=preview)
        chosen_window = preview_window or selection
        if chosen_window is None and permission["permitted"] and preview:
            chosen_window = _default_preview_window(rewritten_seq)
        preview_report = _preview_report(permission, rewritten_seq, chosen_window)
        if preview and permission["permitted"]:
            assert chosen_window is not None
            preview_path = bundle / "preview" / "preview.mp4"
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            if preview_renderer is not None:
                preview_renderer(
                    project,
                    seq.id,
                    preview_path,
                    root=root,
                    window=chosen_window,
                    preview=True,
                )
            else:
                from .media import render as render_media

                render_media(
                    project,
                    seq.id,
                    preview_path,
                    root=root,
                    window=chosen_window,
                    preview=True,
                    overwrite=False,
                )
            if not preview_path.is_file():
                raise ValueError("Preview renderer did not produce a preview file")
            rel = "preview/preview.mp4"
            record = _record_file(records, bundle, rel)
            preview_report.update(
                file=rel,
                sha256=record["sha256"],
                size=record["size"],
            )

        recipe = _rebuild_recipe(
            sequence=rewritten_seq,
            selection=selection,
            engine=engine,
            recipe_file="rebuild.json",
            script_file="rebuild.sh",
        )
        _write_bundle_text(bundle, "rebuild.json", json_text(recipe), records)
        script = _rebuild_script(rewritten_seq, selection)
        _write_bundle_text(bundle, "rebuild.sh", script, records, mode=0o755)

        manifest = _assemble_manifest(
            project=rewritten,
            sequence=rewritten_seq,
            selection=selection,
            name=name,
            deps=deps,
            licenses=licenses_doc,
            layout="bundle",
            engine=engine,
            tools=tools,
            warnings=warnings,
            preview=preview_report,
            project_entry={
                "file": "project.osc.json",
                "sha256": records["project.osc.json"]["sha256"],
                "size": records["project.osc.json"]["size"],
                "revision": rewritten.revision,
                "schema_version": rewritten.schema_version,
            },
            rebuild={
                "format": REBUILD_FORMAT,
                "recipe": "rebuild.json",
                "script": "rebuild.sh",
                "recipe_sha256": records["rebuild.json"]["sha256"],
                "script_sha256": records["rebuild.sh"]["sha256"],
                "steps": [step["id"] for step in recipe["steps"]],
                "outputs": recipe["outputs"],
            },
            notice={
                "file": "NOTICE.txt",
                "sha256": notice_record["sha256"],
                "size": notice_record["size"],
            },
            files=list(records.values()),
        )
        _validate_manifest(manifest)
        _assert_manifest_portable(manifest, root)
        manifest_text, _ = _finalize_bundle_files(bundle, manifest)
        manifest_sha = sha256_bytes(manifest_text.encode("utf8"))

        archive_report = None
        if archive_format is not None:
            files_bytes = {}
            for path in sorted(bundle.rglob("*")):
                if path.is_file():
                    files_bytes[path.relative_to(bundle).as_posix()] = path.read_bytes()
            staging = Path(tempfile.mkdtemp(prefix=".osc-handoff-archive-", dir=output.parent))
            try:
                archive_path = staging / f"bundle.{'tar.gz' if archive_format == 'tar.gz' else archive_format}"
                modes = {"rebuild.sh": 0o755}
                report = write_archive(
                    files_bytes,
                    archive_path,
                    archive_format=archive_format,
                    modes=modes,
                )
                _publish_file(
                    archive_path, output, overwrite=overwrite, protected_root=root
                )
                archive_report = {
                    "format": report["format"],
                    "size": report["size"],
                    "sha256": report["sha256"],
                    "files": report["files"],
                }
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        else:
            _publish_directory(
                temp_dir, output, overwrite=overwrite, protected_root=root
            )
            temp_dir = None  # type: ignore[assignment]
        result_sha = (
            archive_report["sha256"] if archive_report else manifest_sha
        )
        return {
            "format": HANDOFF_FORMAT,
            "output": str(output),
            "layout": "bundle",
            "archive": archive_report,
            "sha256": result_sha,
            "manifest_sha256": manifest_sha,
            "manifest": manifest,
            "files": manifest["files"],
            "dependencies": manifest["dependencies"],
            "licenses": licenses_doc,
            "preview": preview_report,
            "notice": manifest["notice"],
            "rebuild": manifest["rebuild"],
            "warnings": warnings,
        }
    finally:
        if temp_dir is not None and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Integrity verification shared by verify_handoff and preflight


@contextmanager
def _materialized_handoff(path: Path):
    path = Path(path)
    if path.is_dir():
        yield path, None
        return
    if path.is_file():
        with tempfile.TemporaryDirectory(prefix="osc-handoff-") as tmp:
            extraction = extract_archive(path, tmp)
            root = Path(tmp)
            entries = list(root.iterdir())
            if (
                len(entries) == 1
                and entries[0].is_dir()
                and not (root / "handoff.json").exists()
            ):
                root = entries[0]
            yield root, extraction
            return
    raise FileNotFoundError(f"Handoff bundle not found: {path}")


def _read_bundle_manifest(root: Path) -> dict:
    path = root / "handoff.json"
    if not path.is_file():
        raise ValueError("Handoff bundle is missing handoff.json")
    return _validate_manifest(_read_json(path))


def _check_checksum_file(root: Path, manifest: dict) -> dict:
    relative = "checksums.sha256"
    path = resolve_within(root, relative)
    if not path.is_file():
        return {"present": False, "ok": False, "entries": 0, "problems": ["Missing checksums.sha256"]}
    recorded: dict[str, str] = {}
    problems: list[str] = []
    for line in path.read_text(encoding="utf8").splitlines():
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        if not separator or len(digest) != 64:
            problems.append(f"Malformed checksum line: {line[:80]}")
            continue
        try:
            key = safe_relative_path(name).as_posix()
        except ValueError:
            problems.append(f"Unsafe checksum path: {name[:80]}")
            continue
        recorded[key] = digest
    for name, digest in sorted(recorded.items()):
        target = resolve_within(root, name)
        if not target.is_file():
            problems.append(f"Missing {name}")
            continue
        if sha256_file(target) != digest:
            problems.append(f"Mismatch {name}")
    expected = {"handoff.json", *(entry["path"] for entry in manifest.get("files", []))}
    for name in sorted(expected):
        if name not in recorded:
            problems.append(f"Unrecorded {name}")
    return {
        "present": True,
        "ok": not problems,
        "entries": len(recorded),
        "problems": problems,
    }


def _check_bundle_files(root: Path, manifest: dict, *, check_unlisted: bool = True) -> dict:
    state = {
        "total": 0,
        "verified": 0,
        "missing": [],
        "mismatched": [],
        "unexpected": [],
    }
    expected: dict[str, dict] = {}
    for entry in manifest.get("files", []):
        try:
            relative = safe_relative_path(entry["path"]).as_posix()
        except ValueError:
            state["total"] += 1
            state["mismatched"].append(
                {"path": str(entry["path"]), "reason": "unsafe_path"}
            )
            continue
        expected[relative] = entry
    for relative in sorted(expected):
        entry = expected[relative]
        state["total"] += 1
        target = resolve_within(root, relative)
        if not target.is_file():
            state["missing"].append(relative)
            continue
        actual = sha256_file(target)
        size = target.stat().st_size
        if actual != entry.get("sha256") or size != entry.get("size"):
            state["mismatched"].append(
                {
                    "path": relative,
                    "expected_sha256": entry.get("sha256"),
                    "actual_sha256": actual,
                    "expected_size": entry.get("size"),
                    "actual_size": size,
                }
            )
            continue
        state["verified"] += 1
    if manifest.get("layout") == "bundle" and check_unlisted:
        listed = set(expected) | {"handoff.json", "checksums.sha256"}
        for path in sorted(root.rglob("*")):
            if path.is_dir():
                continue
            relative = path.relative_to(root).as_posix()
            if relative not in listed:
                state["unexpected"].append(relative)
    return state


def _check_project(root: Path, manifest: dict) -> dict:
    entry = manifest.get("project") or {}
    file_value = entry.get("file")
    if file_value is None:
        return {"present": False, "checked": False, "ok": True}
    try:
        path = resolve_within(root, file_value)
    except ValueError:
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "errors": ["project path is unsafe"],
        }
    if not path.is_file():
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "error": "project file is missing",
            "errors": ["project file is missing"],
        }
    actual = sha256_file(path)
    try:
        document = Document.model_validate_json(path.read_bytes())
        project = document.current
        load_error = None
    except ValueError as exc:
        project = None
        load_error = str(exc)
    checksum_ok = entry.get("sha256") is None or actual == entry.get("sha256")
    revision_ok = project is None or project.revision == entry.get("revision")
    errors = []
    if not checksum_ok:
        errors.append("project checksum does not match manifest")
    if load_error:
        errors.append(f"project could not be loaded: {load_error}")
    if not revision_ok:
        errors.append("project revision does not match manifest")
    return {
        "present": True,
        "checked": True,
        "ok": not errors,
        "file": file_value,
        "sha256": actual,
        "expected_sha256": entry.get("sha256"),
        "revision": project.revision if project is not None else None,
        "errors": errors,
    }


def _check_notice(root: Path, manifest: dict) -> dict:
    notice = manifest.get("notice") or {}
    file_value = notice.get("file")
    licenses = manifest.get("licenses") or {}
    notices = licenses.get("notices", [])
    reference_errors = []
    known_ids = {item["id"] for item in notices}
    for dep in manifest.get("dependencies", []):
        license_ref = dep.get("license")
        if license_ref and license_ref.get("id") not in known_ids:
            reference_errors.append(
                f"Dependency {dep['id']} references an unknown license notice {license_ref.get('id')}"
            )
    if file_value is None:
        return {
            "present": False,
            "checked": False,
            "ok": not reference_errors,
            "count": len(notices),
            "errors": reference_errors,
        }
    try:
        path = resolve_within(root, file_value)
    except ValueError:
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "count": len(notices),
            "errors": [*reference_errors, "NOTICE.txt path is unsafe"],
        }
    if not path.is_file():
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "count": len(notices),
            "errors": [*reference_errors, "NOTICE.txt is missing"],
        }
    text = path.read_text(encoding="utf8")
    actual = sha256_bytes(text.encode("utf8"))
    errors = list(reference_errors)
    if notice.get("sha256") and actual != notice["sha256"]:
        errors.append("NOTICE.txt checksum does not match manifest")
    for item in notices:
        body = item.get("text")
        if body and body.rstrip() not in text:
            errors.append(f"License text for {item['id']} is not preserved in NOTICE.txt")
    return {
        "present": True,
        "checked": True,
        "ok": not errors,
        "file": file_value,
        "sha256": actual,
        "count": len(notices),
        "errors": errors,
    }


def _check_rebuild(root: Path, manifest: dict) -> dict:
    rebuild = manifest.get("rebuild") or {}
    recipe_file = rebuild.get("recipe")
    script_file = rebuild.get("script")
    if recipe_file is None and script_file is None:
        return {"present": False, "checked": False, "ok": True}
    errors = []
    details = {}
    for key, file_value, sha_key in (
        ("recipe", recipe_file, "recipe_sha256"),
        ("script", script_file, "script_sha256"),
    ):
        if file_value is None:
            errors.append(f"rebuild {key} is not listed")
            continue
        try:
            path = resolve_within(root, file_value)
        except ValueError:
            errors.append(f"rebuild {key} path is unsafe")
            continue
        if not path.is_file():
            errors.append(f"rebuild {key} is missing: {file_value}")
            continue
        digest = sha256_file(path)
        details[key] = {"file": file_value, "sha256": digest}
        expected = rebuild.get(sha_key)
        if expected and digest != expected:
            errors.append(f"rebuild {key} checksum does not match manifest")
    if recipe_file is not None:
        try:
            path = resolve_within(root, recipe_file)
        except ValueError:
            path = None
        if path is not None and path.is_file():
            try:
                recipe = loads_strict(path.read_text(encoding="utf8"))
                if recipe.get("format") != REBUILD_FORMAT:
                    errors.append("rebuild.json has an unsupported format")
                if recipe.get("sequence") != manifest.get("sequence"):
                    errors.append("rebuild.json sequence does not match manifest")
            except ValueError as exc:
                errors.append(f"rebuild.json is invalid: {exc}")
    return {
        "present": True,
        "checked": True,
        "ok": not errors,
        "errors": errors,
        **details,
    }


def _check_preview(root: Path, manifest: dict) -> dict:
    preview = manifest.get("preview") or {}
    file_value = preview.get("file")
    if not preview.get("permitted") and file_value is not None:
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "errors": ["preview is present although redistribution is not permitted"],
        }
    if file_value is None:
        return {
            "present": False,
            "checked": False,
            "ok": True,
            "permitted": bool(preview.get("permitted")),
            "reason": preview.get("reason"),
        }
    try:
        path = resolve_within(root, file_value)
    except ValueError:
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "errors": ["preview path is unsafe"],
        }
    if not path.is_file():
        return {
            "present": True,
            "checked": True,
            "ok": False,
            "file": file_value,
            "errors": ["preview file is missing"],
        }
    actual = sha256_file(path)
    ok = preview.get("sha256") is None or actual == preview.get("sha256")
    return {
        "present": True,
        "checked": True,
        "ok": ok,
        "file": file_value,
        "sha256": actual,
        "size": path.stat().st_size,
        "errors": [] if ok else ["preview checksum does not match manifest"],
    }


def _expected_dependency_digest(dep: dict) -> str | None:
    return dep.get("frozen_sha256") or dep.get("sha256")


def _resolution_expected_digest(dep: dict) -> str | None:
    """Expected digest for the bytes actually resolved for a dependency.

    Bundled frozen dependencies are verified against the frozen artifact;
    unbundled sources (reference or manifest-only) are verified against the
    original source checksum.
    """
    if dep.get("bundle_path") and dep.get("policy") in ("include", "freeze"):
        return dep.get("frozen_sha256") or dep.get("sha256")
    return dep.get("sha256")


def _verify_directory_dependency(target: Path | None, dep: dict) -> dict:
    files = dep.get("files") or []
    verified = 0
    problems: list[dict] = []
    actual_files: list[dict] = []
    if target is None or not target.is_dir():
        name = (
            target.name
            if target is not None
            else str(dep.get("id") or "dependency")
        )
        return {
            "ok": False,
            "type": "missing",
            "files": 0,
            "verified": 0,
            "problems": [{"path": name, "reason": "missing"}],
        }
    for item in files:
        item_path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(item_path, str) or not item_path:
            problems.append({"path": str(item_path), "reason": "unsafe_path"})
            continue
        try:
            candidate = resolve_within(target, item_path)
        except (ValueError, OSError):
            problems.append({"path": item_path, "reason": "unsafe_path"})
            continue
        if not candidate.is_file():
            problems.append({"path": item_path, "reason": "missing"})
            continue
        actual = sha256_file(candidate)
        size = candidate.stat().st_size
        actual_files.append({"path": item["path"], "size": size, "sha256": actual})
        if actual != item.get("sha256") or (
            item.get("size") is not None and size != item.get("size")
        ):
            problems.append(
                {
                    "path": item["path"],
                    "reason": "checksum_mismatch",
                    "expected_sha256": item.get("sha256"),
                    "actual_sha256": actual,
                }
            )
        else:
            verified += 1
    digest, _ = _digest_directory_files(actual_files)
    expected = _expected_dependency_digest(dep)
    match = digest == expected if expected is not None else not problems
    return {
        "ok": match and not problems,
        "type": "directory",
        "files": len(files),
        "verified": verified,
        "sha256": digest,
        "problems": problems,
    }


def _verify_file_dependency(target: Path, dep: dict) -> dict:
    if not target.is_file():
        return {"ok": False, "type": "missing", "reason": "missing"}
    actual = sha256_file(target)
    size = target.stat().st_size
    expected = _expected_dependency_digest(dep)
    ok = expected is None or actual == expected
    result = {
        "ok": ok,
        "type": "file",
        "sha256": actual,
        "size": size,
        "expected_sha256": expected,
    }
    if not ok:
        result["reason"] = "checksum_mismatch"
    return result


def _dependency_is_directory(dep: dict) -> bool:
    return dep.get("files") is not None


def _check_bundled_dependencies(
    root: Path,
    manifest: dict,
    *,
    project: Project | None = None,
    resource_paths: dict[str, str] | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Verify included/frozen dependency bytes; return (reports, blockers, warnings)."""
    resource_paths = resource_paths or {}
    reports: list[dict] = []
    blockers: list[dict] = []
    warnings: list[dict] = []
    for dep in manifest.get("dependencies", []):
        dep_id = dep["id"]
        report: dict[str, Any] = {
            "id": dep_id,
            "kind": dep.get("kind"),
            "policy": dep.get("policy"),
            "required": bool(dep.get("required", True)),
        }
        if dep.get("embedded"):
            report.update(status="embedded", online=True, match=True)
            reports.append(report)
            continue
        bundle_path = dep.get("bundle_path")
        if dep.get("policy") in ("include", "freeze") and bundle_path:
            try:
                target = resolve_within(root, bundle_path)
            except (ValueError, OSError):
                blockers.append(
                    {
                        "code": "unsafe_dependency_path",
                        "dependency": dep_id,
                        "message": f"Dependency {dep_id} has an unsafe bundle path",
                    }
                )
                report.update(status="unsafe", online=False, match=False)
                reports.append(report)
                continue
            if _dependency_is_directory(dep):
                check = _verify_directory_dependency(target, dep)
            else:
                check = _verify_file_dependency(target, dep)
            online = check.get("type") != "missing"
            match = bool(check.get("ok"))
            report.update(
                status="verified" if match else ("changed" if online else "missing"),
                online=online,
                match=match,
                bundle_path=bundle_path,
                sha256=check.get("sha256"),
                expected_sha256=check.get("expected_sha256")
                or _expected_dependency_digest(dep),
                size=check.get("size"),
            )
            if not match:
                descriptor = {
                    "code": "dependency_changed" if online else "dependency_missing",
                    "dependency": dep_id,
                    "message": (
                        f"Bundled dependency {dep_id} does not match its checksum"
                        if online
                        else f"Bundled dependency {dep_id} is missing"
                    ),
                    "expected_sha256": report["expected_sha256"],
                    "actual_sha256": check.get("sha256"),
                }
                if dep.get("required", True):
                    blockers.append(descriptor)
                else:
                    warnings.append(descriptor)
            elif online and dep.get("sha256") is None and _expected_dependency_digest(dep) is None:
                warnings.append(
                    {
                        "code": "unrecorded_checksum",
                        "dependency": dep_id,
                        "message": f"Dependency {dep_id} has no recorded checksum",
                    }
                )
            reports.append(report)
            continue
        # Reference dependencies may resolve beside the bundle (a relative
        # path inside the bundle root). Their absence is reported but is not
        # package corruption; preflight decides whether relink is required.
        reference_target = None
        reference_source = None
        if dep.get("path") and not dep.get("outside_root"):
            try:
                candidate = resolve_within(root, dep["path"])
            except ValueError:
                candidate = None
            if _target_exists(candidate, dep):
                reference_target = candidate
                reference_source = "relative"
        if reference_target is None and project is not None:
            resolution = _resolve_dependency_target(
                dep,
                base_dir=root,
                project=project,
                resource_paths=resource_paths,
                resolve_map={},
                index=None,
            )
            if resolution.get("target") is not None:
                reference_target = resolution["target"]
                reference_source = resolution.get("source")
        if reference_target is not None:
            if _dependency_is_directory(dep):
                check = _verify_directory_dependency(reference_target, dep)
            else:
                check = _verify_file_dependency(reference_target, dep)
            match = bool(check.get("ok"))
            report.update(
                status="verified" if match else "changed",
                online=True,
                match=match,
                sha256=check.get("sha256"),
                expected_sha256=_resolution_expected_digest(dep),
                source=reference_source,
            )
            if not match:
                descriptor = {
                    "code": "dependency_changed",
                    "dependency": dep_id,
                    "message": f"Reference dependency {dep_id} does not match its checksum",
                }
                if dep.get("required", True):
                    blockers.append(descriptor)
                else:
                    warnings.append(descriptor)
        else:
            report.update(status="reference", online=False, match=False)
        reports.append(report)
    return reports, blockers, warnings


def verify_handoff(bundle: Path | str, *, check_unlisted: bool = True) -> dict:
    """Verify a handoff package's checksums, files, project and notice integrity."""
    bundle = Path(bundle)
    with _materialized_handoff(bundle) as (root, extraction):
        manifest = _read_bundle_manifest(root)
        blockers: list[dict] = []
        warnings: list[dict] = []
        for item in _manifest_disclosures(manifest):
            blockers.append(
                {
                    "code": "local_path_disclosure",
                    "field": item["field"],
                    "message": f"Manifest field {item['field']} contains an absolute path",
                }
            )
        files_state = _check_bundle_files(root, manifest, check_unlisted=check_unlisted)
        checksum_state = _check_checksum_file(root, manifest)
        project_state = _check_project(root, manifest)
        notice_state = _check_notice(root, manifest)
        recipe_state = _check_rebuild(root, manifest)
        preview_state = _check_preview(root, manifest)
        loaded_project = None
        resource_paths: dict[str, str] = {}
        if project_state.get("checked") and project_state.get("ok"):
            try:
                project_path = resolve_within(root, manifest["project"]["file"])
                loaded_project = Document.model_validate_json(
                    project_path.read_bytes()
                ).current
                resource_paths = {
                    entry["owner"]: entry["path"]
                    for entry in _asset_resource_paths(loaded_project, root)
                }
            except (ValueError, OSError):
                loaded_project = None
        dependency_reports, dep_blockers, dep_warnings = _check_bundled_dependencies(
            root,
            manifest,
            project=loaded_project,
            resource_paths=resource_paths,
        )
        blockers.extend(dep_blockers)
        warnings.extend(dep_warnings)
        for relative in files_state["missing"]:
            blockers.append(
                {"code": "file_missing", "path": relative, "message": f"Missing file {relative}"}
            )
        for item in files_state["mismatched"]:
            blockers.append(
                {
                    "code": "file_changed",
                    "path": item["path"],
                    "message": f"Checksum mismatch for {item['path']}",
                }
            )
        for relative in files_state["unexpected"]:
            blockers.append(
                {
                    "code": "unexpected_file",
                    "path": relative,
                    "message": f"Unlisted bundle file {relative}",
                }
            )
        if not checksum_state["ok"]:
            blockers.append(
                {
                    "code": "checksums_invalid",
                    "message": "checksums.sha256 is missing or inconsistent",
                    "problems": checksum_state["problems"],
                }
            )
        if not project_state.get("ok", True):
            blockers.append(
                {
                    "code": "project_invalid",
                    "file": project_state.get("file"),
                    "message": "; ".join(project_state.get("errors", [])),
                }
            )
        if not notice_state["ok"]:
            blockers.append(
                {
                    "code": "license_notice_invalid",
                    "message": "; ".join(notice_state.get("errors", [])),
                }
            )
        if not recipe_state["ok"]:
            blockers.append(
                {
                    "code": "rebuild_invalid",
                    "message": "; ".join(recipe_state.get("errors", [])),
                }
            )
        if not preview_state["ok"]:
            blockers.append(
                {
                    "code": "preview_invalid",
                    "message": "; ".join(preview_state.get("errors", [])),
                }
            )
        reference_deps = [
            dep for dep in manifest.get("dependencies", []) if not dep.get("embedded")
        ]
        integrity_ok = not blockers
        ready = integrity_ok and all(
            report.get("status") in ("verified", "embedded")
            for report in dependency_reports
            if report.get("required")
        )
        return {
            "format": VERIFY_FORMAT,
            "ok": integrity_ok,
            "ready": ready,
            "bundle": str(bundle),
            "layout": manifest.get("layout"),
            "name": manifest.get("name"),
            "sequence": manifest.get("sequence"),
            "revision": manifest.get("revision"),
            "files": files_state,
            "checksums": checksum_state,
            "project": project_state,
            "dependencies": dependency_reports,
            "reference_count": len(reference_deps),
            "notice": notice_state,
            "recipe": recipe_state,
            "preview": preview_state,
            "blockers": blockers,
            "warnings": warnings,
            "archive": extraction,
        }


# ---------------------------------------------------------------------------
# Offline preflight and checksum-aware relink resolution


class _SearchIndex:
    def __init__(
        self,
        roots: list[Path],
        wanted_sizes: set[int],
        *,
        max_files: int = 20000,
    ) -> None:
        self.roots = [Path(root).resolve() for root in roots]
        self.wanted_sizes = {size for size in wanted_sizes if isinstance(size, int)}
        self.max_files = max_files
        self.by_name: dict[str, list[Path]] = {}
        self.by_sha: dict[str, list[Path]] = {}
        self.built = False

    def build(self) -> None:
        if self.built:
            return
        count = 0
        for root in self.roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = sorted(
                    name
                    for name in dirnames
                    if name not in _HEAVY_DIRS and not (Path(dirpath) / name).is_symlink()
                )
                for name in sorted(filenames):
                    candidate = Path(dirpath) / name
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    count += 1
                    if count > self.max_files:
                        raise ValueError(
                            "Search roots exceed the configured file limit "
                            f"({self.max_files})"
                        )
                    try:
                        size = candidate.stat().st_size
                    except OSError:
                        continue
                    self.by_name.setdefault(name, []).append(candidate)
                    if size in self.wanted_sizes:
                        try:
                            digest = sha256_file(candidate)
                        except OSError:
                            continue
                        self.by_sha.setdefault(digest, []).append(candidate)
        for mapping in (self.by_name, self.by_sha):
            for key in mapping:
                mapping[key].sort(key=lambda path: (str(path.parent), path.name))
        self.built = True

    def find(
        self,
        *,
        sha256: str | None,
        basename: str,
        size: int | None,
    ) -> tuple[Path | None, str | None]:
        self.build()
        if sha256:
            matches = self.by_sha.get(sha256, [])
            if matches:
                preferred = [path for path in matches if path.name == basename]
                return (preferred or matches)[0], "search_sha256"
        candidates = self.by_name.get(basename, []) if basename else []
        if candidates:
            if size is not None:
                sized = [path for path in candidates if path.stat().st_size == size]
                if sized:
                    return sized[0], "search_name"
            return candidates[0], "search_name"
        return None, None


def _normalize_resolve_map(resolve, base_dir: Path | None) -> dict[str, Path]:
    if resolve is None:
        return {}
    if not isinstance(resolve, dict):
        raise ValueError("resolve must map dependency IDs or paths to file paths")
    normalized: dict[str, Path] = {}
    for key, value in resolve.items():
        if not isinstance(key, str) or not isinstance(value, (str, Path)):
            raise ValueError("resolve entries must be string -> path")
        target = Path(value)
        if not target.is_absolute() and base_dir is not None:
            target = base_dir / target
        normalized[key] = target.resolve(strict=False)
    return normalized


def _owner_project_path(
    dep: dict,
    project: Project | None,
    resource_paths: dict[str, str],
) -> str | None:
    if project is None:
        return None
    kind = dep.get("kind")
    for owner in dep.get("owners", []):
        if kind in ("media", "source_art") and owner.startswith("asset:"):
            asset_id = owner.split(":", 1)[1]
            try:
                return project.asset(asset_id).path
            except ValueError:
                return None
        if kind == "proxy" and owner.startswith("proxy:"):
            asset_id = owner.split(":", 1)[1]
            try:
                return project.asset(asset_id).proxy
            except ValueError:
                return None
        if kind == "composition" and owner.startswith("composition:"):
            asset_id = owner.split(":", 1)[1]
            try:
                asset = project.asset(asset_id)
            except ValueError:
                return None
            return asset.motion.directory if asset.motion else None
        if kind in ("font", "lut"):
            value = resource_paths.get(owner)
            if value:
                return value
    return None


def _target_exists(target: Path | None, dep: dict) -> bool:
    if target is None:
        return False
    if _dependency_is_directory(dep):
        return target.is_dir()
    return target.is_file()


def _candidate_from_path(value: str, base_dir: Path | None) -> Path | None:
    raw = Path(value)
    if not raw.is_absolute() and base_dir is not None:
        raw = base_dir / raw
    return raw.resolve(strict=False)


def _resolve_dependency_target(
    dep: dict,
    *,
    base_dir: Path | None,
    project: Project | None,
    resource_paths: dict[str, str],
    resolve_map: dict[str, Path],
    mappings: list[tuple[Path, Path]] | None = None,
    index: _SearchIndex | None = None,
) -> dict:
    dep_id = dep["id"]
    basename = Path(dep.get("path") or dep.get("bundle_path") or dep_id).name
    # 1. Explicit resolve mapping by ID, logical path, bundle path or basename.
    for key in (dep_id, dep.get("path"), dep.get("bundle_path"), basename):
        if key and key in resolve_map:
            candidate = resolve_map[key]
            if _target_exists(candidate, dep):
                return {"target": candidate, "source": "resolve", "reason": None}
    # 2. Bundled bytes inside the bundle root.
    bundle_path = dep.get("bundle_path")
    if bundle_path and base_dir is not None:
        try:
            candidate = resolve_within(base_dir, bundle_path)
        except ValueError:
            candidate = None
        if _target_exists(candidate, dep):
            return {"target": candidate, "source": "bundle", "reason": None}
    # 3. Project root mappings applied to the owner's current project path.
    owner_value = _owner_project_path(dep, project, resource_paths)
    if mappings and owner_value:
        info = _relink_path_value(owner_value, base_dir or Path("."), mappings, relative=True)
        candidate = Path(info["target"])
        if _target_exists(candidate, dep):
            return {"target": candidate, "source": "mapping", "reason": None}
    # 4. Portable path relative to the base directory.
    portable = dep.get("path")
    if (
        portable
        and base_dir is not None
        and not dep.get("outside_root")
        and not _is_absolute_like(portable)
    ):
        candidate = _candidate_from_path(portable, base_dir)
        if _target_exists(candidate, dep):
            return {"target": candidate, "source": "relative", "reason": None}
    # 5. Owner project path directly (absolute after a previous relink, or
    # relative to the project root).
    if owner_value:
        candidate = _candidate_from_path(owner_value, base_dir)
        if _target_exists(candidate, dep):
            return {"target": candidate, "source": "project", "reason": None}
        if mappings:
            info = _relink_path_value(owner_value, base_dir or Path("."), mappings, relative=True)
            candidate = Path(info["target"])
            if _target_exists(candidate, dep):
                return {"target": candidate, "source": "mapping", "reason": None}
    # 6. Content-identity and basename search across caller search roots.
    if index is not None and not _dependency_is_directory(dep):
        expected = _expected_dependency_digest(dep)
        target, source = index.find(
            sha256=expected,
            basename=basename or _safe_basename(dep_id),
            size=dep.get("size"),
        )
        if target is not None:
            return {"target": target, "source": source, "reason": None}
    return {"target": None, "source": None, "reason": "not_found"}


def _evaluate_dependency_target(
    dep: dict,
    target: Path | None,
    *,
    expected: str | None,
) -> dict:
    if target is None:
        return {"match": False, "actual": None, "reason": "not_found"}
    if _dependency_is_directory(dep):
        check = _verify_directory_dependency(target, {**dep, "frozen_sha256": expected, "sha256": expected})
        if check["type"] == "missing":
            return {"match": False, "actual": None, "reason": "not_found"}
        return {
            "match": bool(check["ok"]),
            "actual": check.get("sha256"),
            "reason": None if check["ok"] else "checksum_mismatch",
            "files": check.get("files"),
        }
    if not target.is_file():
        return {"match": False, "actual": None, "reason": "not_found"}
    actual = sha256_file(target)
    if expected is None:
        return {"match": True, "actual": actual, "reason": None}
    if actual == expected:
        return {"match": True, "actual": actual, "reason": None}
    return {"match": False, "actual": actual, "reason": "checksum_mismatch"}


@contextmanager
def _materialize_manifest_target(
    target: Path | str | dict,
    root: Path | str | None = None,
):
    if isinstance(target, dict):
        yield target, (Path(root).resolve() if root is not None else None), None
        return
    path = Path(target)
    if path.is_dir():
        manifest_path = path / "handoff.json"
        if not manifest_path.is_file():
            raise ValueError("Bundle directory is missing handoff.json")
        base = Path(root).resolve() if root is not None else path.resolve()
        yield _read_json(manifest_path), base, None
        return
    if path.is_file():
        if path.suffix.lower() == ".json":
            manifest = _read_json(path)
            base = Path(root).resolve() if root is not None else path.parent.resolve()
            yield manifest, base, None
            return
        with tempfile.TemporaryDirectory(prefix="osc-handoff-") as tmp:
            extraction = extract_archive(path, tmp)
            materialized = Path(tmp)
            entries = list(materialized.iterdir())
            if (
                len(entries) == 1
                and entries[0].is_dir()
                and not (materialized / "handoff.json").exists()
            ):
                materialized = entries[0]
            yield _read_json(materialized / "handoff.json"), materialized, extraction
            return
    raise FileNotFoundError(f"Handoff manifest or bundle not found: {path}")


def preflight_handoff(
    target: Path | str | dict,
    *,
    root: Path | str | None = None,
    search_roots: tuple[Path | str, ...] | list[Path | str] = (),
    resolve: dict[str, Path | str] | None = None,
    check_tools: bool = True,
    strict_engine: bool = False,
    check_unlisted: bool = True,
) -> dict:
    """Run an offline preflight against a handoff manifest, directory or archive."""
    blockers: list[dict] = []
    warnings: list[dict] = []
    with _materialize_manifest_target(target, root) as (raw_manifest, base_dir, extraction):
        manifest = _validate_manifest(raw_manifest)
        layout = manifest.get("layout")
        for item in _manifest_disclosures(manifest):
            blockers.append(
                {
                    "code": "local_path_disclosure",
                    "field": item["field"],
                    "message": f"Manifest field {item['field']} contains an absolute path",
                }
            )
        project: Project | None = None
        project_state = {"present": False, "checked": False, "ok": True}
        files_state = {"checked": False, "ok": True}
        checksum_state = {"checked": False, "ok": True}
        if layout == "bundle" and base_dir is not None:
            files_state = _check_bundle_files(
                base_dir, manifest, check_unlisted=check_unlisted
            )
            checksum_state = _check_checksum_file(base_dir, manifest)
            project_state = _check_project(base_dir, manifest)
            for relative in files_state["missing"]:
                blockers.append(
                    {
                        "code": "file_missing",
                        "path": relative,
                        "message": f"Missing file {relative}",
                    }
                )
            for item in files_state["mismatched"]:
                blockers.append(
                    {
                        "code": "file_changed",
                        "path": item["path"],
                        "message": f"Checksum mismatch for {item['path']}",
                    }
                )
            for relative in files_state["unexpected"]:
                blockers.append(
                    {
                        "code": "unexpected_file",
                        "path": relative,
                        "message": f"Unlisted bundle file {relative}",
                    }
                )
            if not checksum_state["ok"]:
                blockers.append(
                    {
                        "code": "checksums_invalid",
                        "message": "checksums.sha256 is missing or inconsistent",
                        "problems": checksum_state["problems"],
                    }
                )
            if not project_state.get("ok", True):
                blockers.append(
                    {
                        "code": "project_invalid",
                        "file": project_state.get("file"),
                        "message": "; ".join(project_state.get("errors", [])),
                    }
                )
        elif base_dir is not None:
            project_state = _check_project(base_dir, manifest)
            if not project_state.get("ok", True):
                blockers.append(
                    {
                        "code": "project_invalid",
                        "file": project_state.get("file"),
                        "message": "; ".join(project_state.get("errors", [])),
                    }
                )
                project_state = {"present": False, "checked": False, "ok": True}
            files_state = {"checked": False, "ok": True, "note": "manifest layout"}
            checksum_state = {"checked": False, "ok": True, "note": "manifest layout"}

        if project_state.get("checked") and project_state.get("ok"):
            try:
                project_path = resolve_within(base_dir, manifest["project"]["file"])
                project = Document.model_validate_json(project_path.read_bytes()).current
            except (ValueError, OSError):
                project = None

        notice_state = _check_notice(base_dir, manifest) if base_dir is not None else {
            "present": False,
            "checked": False,
            "ok": True,
            "count": manifest["licenses"].get("count", 0),
            "errors": [],
        }
        if not notice_state["ok"]:
            blockers.append(
                {
                    "code": "license_notice_invalid",
                    "message": "; ".join(notice_state.get("errors", [])),
                }
            )
        recipe_state = _check_rebuild(base_dir, manifest) if base_dir is not None else {
            "present": False,
            "checked": False,
            "ok": True,
        }
        if not recipe_state["ok"]:
            blockers.append(
                {
                    "code": "rebuild_invalid",
                    "message": "; ".join(recipe_state.get("errors", [])),
                }
            )
        preview_state = _check_preview(base_dir, manifest) if base_dir is not None else {
            "present": False,
            "checked": False,
            "ok": True,
        }
        if not preview_state["ok"]:
            blockers.append(
                {
                    "code": "preview_invalid",
                    "message": "; ".join(preview_state.get("errors", [])),
                }
            )

        resource_paths = (
            {entry["owner"]: entry["path"] for entry in _asset_resource_paths(project, base_dir)}
            if project is not None and base_dir is not None
            else {}
        )
        resolve_map = _normalize_resolve_map(resolve, base_dir)
        wanted_sizes = {
            dep.get("size")
            for dep in manifest["dependencies"]
            if isinstance(dep.get("size"), int)
        }
        index = _SearchIndex([Path(path) for path in search_roots], wanted_sizes)
        dependency_reports: list[dict] = []
        for dep in manifest["dependencies"]:
            dep_id = dep["id"]
            report: dict[str, Any] = {
                "id": dep_id,
                "kind": dep.get("kind"),
                "policy": dep.get("policy"),
                "required": bool(dep.get("required", True)),
            }
            if dep.get("embedded"):
                report.update(status="embedded", online=True, match=True)
                dependency_reports.append(report)
                continue
            if dep.get("policy") in ("include", "freeze") and dep.get("bundle_path") and base_dir is not None:
                try:
                    target = resolve_within(base_dir, dep["bundle_path"])
                except (ValueError, OSError):
                    blockers.append(
                        {
                            "code": "unsafe_dependency_path",
                            "dependency": dep_id,
                            "message": f"Dependency {dep_id} has an unsafe bundle path",
                        }
                    )
                    report.update(
                        status="unsafe",
                        online=False,
                        match=False,
                        bundle_path=dep.get("bundle_path"),
                    )
                    dependency_reports.append(report)
                    continue
                if _dependency_is_directory(dep):
                    check = _verify_directory_dependency(target, dep)
                    online = check.get("type") != "missing"
                    actual = check.get("sha256")
                    match = bool(check.get("ok"))
                else:
                    file_check = _verify_file_dependency(target, dep) if target else {"ok": False, "type": "missing"}
                    check = file_check
                    online = file_check.get("type") != "missing"
                    actual = file_check.get("sha256")
                    match = bool(file_check.get("ok"))
                expected = _expected_dependency_digest(dep)
                report.update(
                    status="verified" if match else ("changed" if online else "missing"),
                    online=online,
                    match=match,
                    bundle_path=dep.get("bundle_path"),
                    sha256=actual,
                    expected_sha256=expected,
                    size=check.get("size"),
                    source="bundle",
                )
                if not match:
                    descriptor = {
                        "code": "dependency_changed" if online else "dependency_missing",
                        "dependency": dep_id,
                        "message": (
                            f"Bundled dependency {dep_id} does not match its checksum"
                            if online
                            else f"Bundled dependency {dep_id} is missing"
                        ),
                        "expected_sha256": expected,
                        "actual_sha256": actual,
                    }
                    if dep.get("required", True):
                        blockers.append(descriptor)
                    else:
                        warnings.append(descriptor)
                dependency_reports.append(report)
                continue
            resolution = _resolve_dependency_target(
                dep,
                base_dir=base_dir,
                project=project,
                resource_paths=resource_paths,
                resolve_map=resolve_map,
                index=index,
            )
            target = resolution["target"]
            expected = _resolution_expected_digest(dep)
            evaluation = _evaluate_dependency_target(dep, target, expected=expected)
            match = evaluation["match"]
            online = target is not None
            if match:
                status = "verified" if expected is not None else "online"
                if expected is None:
                    warnings.append(
                        {
                            "code": "unrecorded_checksum",
                            "dependency": dep_id,
                            "message": f"Dependency {dep_id} has no recorded checksum",
                        }
                    )
            elif online:
                status = "changed"
            else:
                status = "missing"
            report.update(
                status=status,
                online=online,
                match=match,
                sha256=evaluation.get("actual"),
                expected_sha256=expected,
                source=resolution.get("source"),
                resolved=str(target) if target is not None else None,
                reason=evaluation.get("reason"),
            )
            if not match:
                descriptor = {
                    "code": "dependency_changed" if online else "dependency_missing",
                    "dependency": dep_id,
                    "kind": dep.get("kind"),
                    "policy": dep.get("policy"),
                    "message": (
                        f"Dependency {dep_id} checksum mismatch; relink with --replace to accept "
                        "different content"
                        if online
                        else f"Dependency {dep_id} ({dep.get('kind')}) is missing; relink is required"
                    ),
                    "expected_sha256": expected,
                    "actual_sha256": evaluation.get("actual"),
                }
                if dep.get("required", True):
                    blockers.append(descriptor)
                else:
                    warnings.append(descriptor)
            dependency_reports.append(report)

        tools_state: list[dict] = []
        if check_tools:
            recorded = manifest.get("tools", [])
            recorded_by_name = {entry["name"]: entry for entry in recorded}
            names = sorted(
                set(recorded_by_name)
                | (set(DEFAULT_TOOLS_REQUIRED) if not recorded else set())
            )
            for name in names:
                was = recorded_by_name.get(name, {"name": name, "found": False, "version": None, "required": name in DEFAULT_TOOLS_REQUIRED})
                now = _probe_tool(name)
                required = bool(was.get("required"))
                entry = {
                    "name": name,
                    "required": required,
                    "recorded_found": bool(was.get("found")),
                    "recorded_version": was.get("version"),
                    "found": now["found"],
                    "version": now["version"],
                    "matches": bool(
                        was.get("found") == now["found"]
                        and was.get("version") == now["version"]
                    ),
                }
                tools_state.append(entry)
                if required and not now["found"]:
                    blockers.append(
                        {
                            "code": "tool_missing",
                            "tool": name,
                            "message": f"Required external tool is missing: {name}",
                        }
                    )
                elif not now["found"]:
                    warnings.append(
                        {
                            "code": "optional_tool_missing",
                            "tool": name,
                            "message": f"Optional external tool is not installed: {name}",
                        }
                    )
                elif was.get("found") and not entry["matches"]:
                    warnings.append(
                        {
                            "code": "tool_version_changed",
                            "tool": name,
                            "recorded": was.get("version"),
                            "current": now["version"],
                            "message": f"Tool {name} version differs from the manifest",
                        }
                    )
                elif was.get("required") and not was.get("found"):
                    warnings.append(
                        {
                            "code": "tool_now_available",
                            "tool": name,
                            "recorded": None,
                            "current": now["version"],
                            "message": f"Required tool {name} was missing at packaging and is now installed",
                        }
                    )

        current_engine = engine_info()
        recorded_engine = manifest.get("engine") or {}
        engine_matches = recorded_engine.get("openscissors") == current_engine.get("openscissors")
        engine_state = {
            "recorded": recorded_engine,
            "current": current_engine,
            "matches": engine_matches,
            "schema_matches": recorded_engine.get("project_schema")
            == current_engine.get("project_schema"),
        }
        if not engine_state["schema_matches"]:
            blockers.append(
                {
                    "code": "engine_schema_mismatch",
                    "message": "Project schema version differs from the running engine",
                }
            )
        if not engine_matches:
            descriptor = {
                "code": "engine_version_changed",
                "recorded": recorded_engine.get("openscissors"),
                "current": current_engine.get("openscissors"),
                "message": "OpenScissors version differs from the manifest",
            }
            if strict_engine:
                blockers.append(descriptor)
            else:
                warnings.append(descriptor)

        warnings.extend(manifest.get("warnings", []))
        unique_warnings = []
        seen_warning_keys = set()
        for item in warnings:
            key = json.dumps(item, sort_keys=True, ensure_ascii=False)
            if key in seen_warning_keys:
                continue
            seen_warning_keys.add(key)
            unique_warnings.append(item)
        return {
            "format": PREFLIGHT_FORMAT,
            "ok": not blockers,
            "offline": True,
            "layout": layout,
            "target": str(target) if not isinstance(target, dict) else None,
            "name": manifest.get("name"),
            "sequence": manifest.get("sequence"),
            "revision": manifest.get("revision"),
            "blockers": blockers,
            "warnings": unique_warnings,
            "project": project_state,
            "files": files_state,
            "checksums": checksum_state,
            "dependencies": dependency_reports,
            "tools": tools_state,
            "engine": engine_state,
            "licenses": notice_state,
            "recipe": recipe_state,
            "preview": preview_state,
            "archive": extraction,
        }


# ---------------------------------------------------------------------------
# Checksum-aware relink and resealing


def _atomic_copy_file(source: Path, destination: Path) -> tuple[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as reader, tempfile.NamedTemporaryFile(
        dir=destination.parent, delete=False
    ) as temp:
        temporary = Path(temp.name)
        try:
            shutil.copyfileobj(reader, temp, length=1024 * 1024)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return sha256_file(destination), destination.stat().st_size


def _atomic_copy_tree(source: Path, destination: Path, files: list[dict]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".osc-replace-", dir=destination.parent))
    try:
        for item in files:
            target_rel = item["path"]
            staged = resolve_within(staging, target_rel)
            staged.parent.mkdir(parents=True, exist_ok=True)
            _atomic_copy_file(source / target_rel, staged)
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or not destination.is_dir():
                raise ValueError(
                    f"Refusing to replace non-directory bundle path: {destination.name}"
                )
            backup_parent = Path(
                tempfile.mkdtemp(prefix=".osc-replace-old-", dir=destination.parent)
            )
            backup = backup_parent / "old"
            try:
                os.replace(destination, backup)
                try:
                    os.replace(staging, destination)
                except BaseException:
                    os.replace(backup, destination)
                    raise
            finally:
                shutil.rmtree(backup_parent, ignore_errors=True)
        else:
            os.replace(staging, destination)
        staging = None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def _component_bundle_relative(dep: dict) -> str:
    for candidate in (dep.get("bundle_path"), dep.get("path")):
        if isinstance(candidate, str) and candidate.startswith(".osc/components/"):
            try:
                relative = safe_relative_path(candidate).as_posix()
            except ValueError:
                continue
            if relative.startswith(".osc/components/"):
                return relative
    return f".osc/components/{_slug(dep['id'], 'component')}"


def _replace_bundled_dependency(
    target: Path,
    dep: dict,
    root: Path,
    files_records: dict[str, dict],
    *,
    write: bool,
    digest: str,
    scan: dict | None = None,
) -> str:
    if dep.get("kind") == "component":
        relative = _component_bundle_relative(dep)
        tree_scan = scan if scan is not None else _scan_directory(target)
        if write:
            destination = resolve_within(root, relative)
            _atomic_copy_tree(target, destination, tree_scan["files"])
            for item in tree_scan["files"]:
                dest_rel = f"{relative}/{item['path']}"
                dest = resolve_within(root, dest_rel)
                files_records[dest_rel] = _path_record(dest, dest_rel)
        return relative
    if target.is_dir():
        tree_scan = scan if scan is not None else _scan_directory(target)
        relative_root = f"dependencies/trees/{digest[:2]}/{digest}"
        if write:
            destination = resolve_within(root, relative_root)
            _atomic_copy_tree(target, destination, tree_scan["files"])
            for item in tree_scan["files"]:
                dest_rel = f"{relative_root}/{item['path']}"
                dest = resolve_within(root, dest_rel)
                files_records[dest_rel] = _path_record(dest, dest_rel)
        return relative_root
    relative = f"dependencies/sha256/{digest[:2]}/{digest}{_safe_suffix(target)}"
    if write:
        destination = resolve_within(root, relative)
        _atomic_copy_file(target, destination)
        files_records[relative] = _path_record(destination, relative)
    return relative


def _is_content_addressed_bundle_path(relative: str) -> bool:
    parts = relative.split("/")
    if len(parts) != 4 or parts[0] != "dependencies":
        return False
    if parts[1] not in ("sha256", "trees"):
        return False
    prefix, name = parts[2], parts[3]
    if not re.fullmatch(r"[0-9a-f]{2}", prefix):
        return False
    if parts[1] == "trees":
        return bool(re.fullmatch(r"[0-9a-f]{64}", name))
    return bool(re.fullmatch(r"[0-9a-f]{64}(\.[A-Za-z0-9]{1,10})?", name))


def _remove_stale_bundle_paths(
    root: Path,
    stale_paths: list[str],
    deps: list[dict],
    project: Project,
) -> None:
    if not stale_paths:
        return
    referenced_deps = {
        dep.get("bundle_path")
        for dep in deps
        if isinstance(dep.get("bundle_path"), str)
    }
    project_values = {value for _, value in _project_path_values(project)}
    for old_path in sorted(set(stale_paths)):
        if not isinstance(old_path, str):
            continue
        try:
            relative = safe_relative_path(old_path).as_posix()
        except ValueError:
            continue
        if not _is_content_addressed_bundle_path(relative):
            continue
        if relative in referenced_deps:
            continue
        if any(
            value == relative or value.startswith(relative + "/")
            for value in project_values
        ):
            continue
        try:
            target = resolve_within(root, relative)
        except (ValueError, OSError):
            continue
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink()


def _copy_dependency_bytes_for_relink(
    target: Path,
    dep: dict,
    root: Path,
    files_records: dict[str, dict],
    *,
    write: bool = True,
) -> str:
    if dep.get("kind") == "component":
        relative = _component_bundle_relative(dep)
        scan = _scan_directory(target)
        if write:
            destination = resolve_within(root, relative)
            _atomic_copy_tree(target, destination, scan["files"])
            for item in scan["files"]:
                dest_rel = f"{relative}/{item['path']}"
                dest = resolve_within(root, dest_rel)
                files_records[dest_rel] = _path_record(dest, dest_rel)
        return relative
    if target.is_dir():
        scan = _scan_directory(target)
        digest = scan["sha256"]
        relative_root = f"dependencies/trees/{digest[:2]}/{digest}"
        if write:
            destination = resolve_within(root, relative_root)
            _atomic_copy_tree(target, destination, scan["files"])
            for item in scan["files"]:
                dest_rel = f"{relative_root}/{item['path']}"
                dest = resolve_within(root, dest_rel)
                files_records[dest_rel] = _path_record(dest, dest_rel)
        return relative_root
    digest = sha256_file(target)
    relative = f"dependencies/sha256/{digest[:2]}/{digest}{_safe_suffix(target)}"
    if write:
        destination = resolve_within(root, relative)
        _atomic_copy_file(target, destination)
        files_records[relative] = _path_record(destination, relative)
    return relative


def relink_handoff(
    bundle: Path | str,
    mappings=None,
    *,
    resolve: dict[str, Path | str] | None = None,
    search_roots: tuple[Path | str, ...] | list[Path | str] = (),
    write: bool = True,
    relative: bool = True,
    copy: bool = False,
    replace: bool = False,
    require_online: bool = False,
) -> dict:
    """Resolve offline or moved dependencies with checksum verification."""
    bundle = Path(bundle)
    if not bundle.is_dir():
        raise ValueError(
            "Extract the handoff archive before relinking; use extract_archive first"
        )
    root = bundle.resolve()
    manifest = _read_bundle_manifest(root)
    project_entry = manifest.get("project") or {}
    if project_entry.get("file") is None:
        raise ValueError("Handoff manifest has no project file to relink")
    project_path = resolve_within(root, project_entry["file"])
    if not project_path.is_file():
        raise FileNotFoundError("Handoff bundle is missing its project file")
    document = Document.model_validate_json(project_path.read_bytes())
    project = document.current
    resource_paths = {
        entry["owner"]: entry["path"] for entry in _asset_resource_paths(project, root)
    }
    normalized_mappings = _normalize_mappings(mappings)
    resolve_map = _normalize_resolve_map(resolve, root)
    deps = [dict(dep) for dep in manifest.get("dependencies", [])]
    wanted_sizes = {
        dep.get("size") for dep in deps if isinstance(dep.get("size"), int)
    }
    index = _SearchIndex([Path(path) for path in search_roots], wanted_sizes)
    files_records = {entry["path"]: dict(entry) for entry in manifest.get("files", [])}

    asset_paths: dict[str, str] = {}
    proxy_paths: dict[str, str] = {}
    motion_dirs: dict[str, str] = {}
    resource_updates: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    dependency_reports: list[dict] = []
    relinked: list[dict] = []
    replaced: list[dict] = []
    unresolved: list[dict] = []
    copied: list[dict] = []
    stale_bundle_paths: list[str] = []

    for dep in deps:
        dep_id = dep["id"]
        report: dict[str, Any] = {
            "id": dep_id,
            "kind": dep.get("kind"),
            "policy": dep.get("policy"),
            "required": bool(dep.get("required", True)),
            "old_path": dep.get("bundle_path") or dep.get("path"),
        }
        if dep.get("embedded"):
            report.update(status="embedded", online=True, match=True)
            dependency_reports.append(report)
            continue
        resolution = _resolve_dependency_target(
            dep,
            base_dir=root,
            project=project,
            resource_paths=resource_paths,
            resolve_map=resolve_map,
            mappings=normalized_mappings,
            index=index,
        )
        target = resolution["target"]
        expected = _resolution_expected_digest(dep)
        evaluation = _evaluate_dependency_target(dep, target, expected=expected)
        action = None
        if target is None:
            status = "unresolved"
            reason = "not_found"
        elif evaluation["match"]:
            status = "verified" if resolution["source"] == "bundle" else "relinked"
            reason = None
        elif replace and _target_exists(target, dep):
            status = "replaced"
            action = "replaced"
            reason = None
            old_expected = expected
            bundled_artifact = bool(dep.get("bundle_path")) and dep.get("policy") in (
                "include",
                "freeze",
            )
            old_bundle_path = dep.get("bundle_path") if bundled_artifact else None
            scan = None
            if _dependency_is_directory(dep):
                scan = _scan_directory(target)
                dep["files"] = scan["files"]
                dep["size"] = scan["size"]
                new_digest = scan["sha256"]
            else:
                new_digest = sha256_file(target)
                dep["size"] = target.stat().st_size
            if dep.get("frozen") and bundled_artifact:
                dep["frozen_sha256"] = new_digest
            else:
                dep["sha256"] = new_digest
                if dep.get("frozen") and dep.get("frozen_sha256") is not None:
                    dep["frozen_sha256"] = new_digest
            if bundled_artifact:
                new_bundle_path = _replace_bundled_dependency(
                    target,
                    dep,
                    root,
                    files_records,
                    write=write,
                    digest=new_digest,
                    scan=scan,
                )
                dep["bundle_path"] = new_bundle_path
                report["bundle_path"] = new_bundle_path
                if old_bundle_path and old_bundle_path != new_bundle_path:
                    stale_bundle_paths.append(old_bundle_path)
            replaced.append(
                {
                    "id": dep_id,
                    "kind": dep.get("kind"),
                    "old_sha256": old_expected,
                    "new_sha256": new_digest,
                    "resolved": str(target),
                }
            )
            evaluation = {"match": True, "actual": new_digest, "reason": None}
        else:
            status = "unresolved" if not _target_exists(target, dep) else "changed"
            reason = evaluation.get("reason") or "checksum_mismatch"
        actual = evaluation.get("actual")
        if status in ("verified", "relinked", "replaced"):
            dep["online"] = True
            new_value = None
            dep_kind = dep.get("kind")
            bundled = dep.get("policy") in ("include", "freeze")
            old_owner_value = _owner_project_path(dep, project, resource_paths)
            if copy and dep.get("policy") == "reference":
                if not target.is_file() and not target.is_dir():
                    raise ValueError(f"Cannot copy missing dependency {dep_id}")
                copy_relative = _copy_dependency_bytes_for_relink(
                    target, dep, root, files_records, write=write
                )
                dep["policy"] = "include"
                dep["bundle_path"] = copy_relative
                dep["online"] = True
                if dep.get("frozen"):
                    dep["frozen_sha256"] = actual
                else:
                    dep["sha256"] = actual
                    if _dependency_is_directory(dep):
                        scan = _scan_directory(target)
                        dep["files"] = scan["files"]
                        dep["size"] = scan["size"]
                report["policy"] = "include"
                report["bundle_path"] = copy_relative
                report["copied"] = True
                copied.append(
                    {
                        "id": dep_id,
                        "path": copy_relative,
                        "sha256": actual,
                        "resolved": str(target),
                    }
                )
                new_value = copy_relative
            elif bundled and dep.get("bundle_path"):
                new_value = dep["bundle_path"]
                if not target.is_relative_to(root):
                    # Verified external copy: leave the manifest bundle path in
                    # place; the project keeps referencing the bundled bytes.
                    new_value = dep["bundle_path"]
            else:
                if relative:
                    try:
                        new_value = target.relative_to(root).as_posix()
                    except ValueError:
                        new_value = str(target)
                else:
                    new_value = str(target)
                try:
                    inside = target.relative_to(root).as_posix()
                except ValueError:
                    inside = None
                if inside is not None and dep.get("policy") == "reference":
                    dep["path"] = inside
                    dep["outside_root"] = False
            if dep_kind in ("media", "source_art") and dep.get("owners"):
                for owner in dep["owners"]:
                    if owner.startswith("asset:"):
                        asset_id = owner.split(":", 1)[1]
                        asset_paths[asset_id] = new_value
                        try:
                            asset = project.asset(asset_id)
                        except ValueError:
                            asset = None
                        if asset is not None:
                            if action == "replaced" or asset.info.fingerprint is None:
                                fingerprints[asset_id] = actual
            elif dep_kind == "proxy":
                for owner in dep.get("owners", []):
                    if owner.startswith("proxy:"):
                        proxy_paths[owner.split(":", 1)[1]] = new_value
            elif dep_kind == "composition":
                for owner in dep.get("owners", []):
                    if owner.startswith("composition:"):
                        motion_dirs[owner.split(":", 1)[1]] = new_value
            elif dep_kind in ("font", "lut"):
                for owner in dep.get("owners", []):
                    resource_updates[owner] = new_value
            if status == "relinked" and not copied and not copy:
                comparable = old_owner_value if old_owner_value is not None else dep.get("path")
                if new_value == comparable:
                    status = "verified"
            report.update(
                status=status,
                online=True,
                match=True,
                sha256=actual,
                expected_sha256=expected,
                resolved=str(target),
                source=resolution.get("source"),
                new_path=new_value,
            )
            if status == "relinked":
                relinked.append(
                    {
                        "id": dep_id,
                        "kind": dep_kind,
                        "old_path": report["old_path"],
                        "new_path": new_value,
                        "sha256": actual,
                    }
                )
        else:
            dep["online"] = False
            unresolved.append(
                {
                    **report,
                    "status": status,
                    "reason": reason,
                    "expected_sha256": expected,
                    "actual_sha256": actual,
                    "resolved": str(target) if target is not None else None,
                }
            )
            report.update(
                status=status,
                online=False,
                match=False,
                reason=reason,
                expected_sha256=expected,
                actual_sha256=actual,
                resolved=str(target) if target is not None else None,
            )
        dependency_reports.append(report)

    required_unresolved = [item for item in unresolved if item.get("required", True)]
    if require_online and required_unresolved:
        reasons = []
        for item in required_unresolved[:8]:
            reason = item.get("reason") or "unresolved"
            reasons.append(f"{item['id']} ({reason})")
        raise ValueError("Relink failed: " + "; ".join(reasons))

    updated_project = _apply_project_paths(
        project,
        asset_paths=asset_paths,
        proxy_paths=proxy_paths,
        motion_dirs=motion_dirs,
        resource_paths=resource_updates,
        fingerprints=fingerprints,
    )
    manifest["dependencies"] = sorted(deps, key=lambda item: item["id"])
    result: dict[str, Any] = {
        "format": RELINK_FORMAT,
        "ok": not required_unresolved,
        "bundle": str(bundle),
        "written": False,
        "dependencies": dependency_reports,
        "relinked": relinked,
        "replaced": replaced,
        "copied": copied,
        "unresolved": unresolved,
        "project": {
            "file": project_entry.get("file"),
            "revision": updated_project.revision,
            "changed": updated_project != project,
        },
    }
    if not write:
        return result

    _write_document(_update(document, current=updated_project), project_path)
    project_record = _path_record(project_path, project_entry["file"])
    manifest["project"] = {
        **project_entry,
        "sha256": project_record["sha256"],
        "size": project_record["size"],
        "revision": updated_project.revision,
        "schema_version": updated_project.schema_version,
    }
    manifest["revision"] = updated_project.revision
    _remove_stale_bundle_paths(root, stale_bundle_paths, deps, updated_project)
    manifest["files"] = _bundle_files_records(root)
    _validate_manifest(manifest)
    _assert_manifest_portable(manifest, root)
    manifest_text, _ = _finalize_bundle_files(root, manifest)
    result["written"] = True
    result["project"]["sha256"] = project_record["sha256"]
    result["manifest_sha256"] = sha256_bytes(manifest_text.encode("utf8"))
    return result


def reseal_handoff(bundle: Path | str) -> dict:
    """Refresh project checksum, file list and checksums after an edit."""
    bundle = Path(bundle)
    if not bundle.is_dir():
        raise ValueError("Extract the handoff archive before resealing")
    root = bundle.resolve()
    manifest = _read_bundle_manifest(root)
    project_entry = manifest.get("project") or {}
    if project_entry.get("file") is not None:
        project_path = resolve_within(root, project_entry["file"])
        if not project_path.is_file():
            raise FileNotFoundError("Handoff bundle is missing its project file")
        document = Document.model_validate_json(project_path.read_bytes())
        project = document.current
        lock_path = Path(str(project_path) + ".lock")
        if lock_path.exists() and lock_path.is_file() and lock_path.stat().st_size == 0:
            lock_path.unlink()
        record = _path_record(project_path, project_entry["file"])
        manifest["project"] = {
            **project_entry,
            "sha256": record["sha256"],
            "size": record["size"],
            "revision": project.revision,
            "schema_version": project.schema_version,
        }
        manifest["revision"] = project.revision
        selection_path = root / "selection.json"
        if selection_path.is_file():
            try:
                selection = loads_strict(selection_path.read_text(encoding="utf8"))
            except ValueError:
                selection = None
            if (
                isinstance(selection, dict)
                and selection.get("format") == SELECTION_FORMAT
                and selection.get("revision") != project.revision
            ):
                selection["revision"] = project.revision
                selection_path.write_text(json_text(selection), encoding="utf8")
        preview = manifest.get("preview") or {}
        if preview.get("file") is not None:
            preview_path = resolve_within(root, preview["file"])
            if preview_path.is_file():
                preview_record = _path_record(preview_path, preview["file"])
                preview["sha256"] = preview_record["sha256"]
                preview["size"] = preview_record["size"]
    manifest["files"] = _bundle_files_records(root)
    _validate_manifest(manifest)
    _assert_manifest_portable(manifest, root)
    manifest_text, _ = _finalize_bundle_files(root, manifest)
    return {
        "format": HANDOFF_FORMAT,
        "bundle": str(bundle),
        "sealed": True,
        "revision": manifest.get("revision"),
        "files": len(manifest["files"]),
        "manifest_sha256": sha256_bytes(manifest_text.encode("utf8")),
        "checksums_sha256": sha256_file(root / "checksums.sha256"),
    }


def edit_handoff_project(
    bundle: Path | str,
    *operations,
    expected: int | None = None,
) -> dict:
    """Apply ordinary Store operations to a package project and reseal."""
    bundle = Path(bundle)
    if not bundle.is_dir():
        raise ValueError("Extract the handoff archive before editing")
    root = bundle.resolve()
    manifest = _read_bundle_manifest(root)
    project_entry = manifest.get("project") or {}
    if project_entry.get("file") is None:
        raise ValueError("Handoff manifest has no project file to edit")
    project_path = resolve_within(root, project_entry["file"])
    if not project_path.is_file():
        raise FileNotFoundError("Handoff bundle is missing its project file")
    store = Store(project_path)
    before = store.load().revision
    project = store.commit(*operations, expected=expected)
    changed = project.revision != before
    lock_path = Path(str(project_path) + ".lock")
    try:
        if lock_path.exists() and lock_path.stat().st_size == 0:
            lock_path.unlink()
    except OSError:
        pass
    seal = reseal_handoff(bundle)
    return {
        "format": HANDOFF_FORMAT,
        "bundle": str(bundle),
        "revision": project.revision,
        "changed": changed,
        "seal": seal,
    }


# ---------------------------------------------------------------------------
# Independent NLE exchange loss report audit


def _validate_loss_report(report: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, dict):
        return ["loss report is not an object"]
    if report.get("format") != "openscissors.loss-report/1":
        errors.append("unexpected loss report format")
    losses = report.get("losses")
    if not isinstance(losses, list):
        errors.append("losses must be a list")
        return errors
    if report.get("count") != len(losses):
        errors.append("loss count does not equal losses length")
    by_category: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    seen: set[str] = set()
    for index, item in enumerate(losses):
        if not isinstance(item, dict):
            errors.append(f"loss #{index} is not an object")
            continue
        for key in ("code", "category", "severity", "target", "message"):
            if not isinstance(item.get(key), str) or not item.get(key):
                errors.append(f"loss #{index} missing {key}")
        if item.get("severity") not in ("lossy", "approximated", "unsupported"):
            errors.append(f"loss #{index} has invalid severity")
        if not isinstance(item.get("details"), dict):
            errors.append(f"loss #{index} details must be an object")
        if "preserved_by_extension" not in item:
            errors.append(f"loss #{index} missing preserved_by_extension flag")
        key = json.dumps(
            [item.get("code"), item.get("category"), item.get("target"), item.get("details")],
            sort_keys=True,
            ensure_ascii=False,
        )
        if key in seen:
            errors.append(f"duplicate loss entry at #{index}")
        seen.add(key)
        by_category[item.get("category", "")] = by_category.get(item.get("category", ""), 0) + 1
        by_severity[item.get("severity", "")] = by_severity.get(item.get("severity", ""), 0) + 1
    counts = report.get("counts") or {}
    if counts.get("by_category") != dict(sorted(by_category.items())):
        errors.append("category counts do not match losses")
    if counts.get("by_severity") != dict(sorted(by_severity.items())):
        errors.append("severity counts do not match losses")
    if report.get("has_unsupported") != any(
        item.get("severity") == "unsupported" for item in losses if isinstance(item, dict)
    ):
        errors.append("has_unsupported flag is inconsistent")
    return errors


def _validate_edl_structure(content: str, sequence, project: Project) -> dict:
    checks: list[str] = []
    errors: list[str] = []
    lines = content.splitlines()
    if not any(line.startswith("TITLE:") for line in lines):
        errors.append("missing TITLE header")
    else:
        checks.append("title header")
    if not any(line.startswith("FCM:") for line in lines):
        errors.append("missing FCM header")
    else:
        checks.append("fcm header")
    event_re = re.compile(
        r"^(\d{3,})\s+(\S+)\s+(\S+)\s+(.*?)\s*"
        r"(\d+:\d{2}:\d{2}[:;]\d{2,})\s+(\d+:\d{2}:\d{2}[:;]\d{2,})\s+"
        r"(\d+:\d{2}:\d{2}[:;]\d{2,})\s+(\d+:\d{2}:\d{2}[:;]\d{2,})\s*$"
    )
    events = 0
    for line in lines:
        match = event_re.match(line)
        if match:
            events += 1
    if events == 0:
        errors.append("no EDL events found")
    else:
        checks.append(f"{events} event lines")
    return {"format": "edl", "valid": not errors, "errors": errors, "checks": checks, "events": events}


def _validate_fcpxml_structure(content: str, sequence, project: Project) -> dict:
    checks: list[str] = []
    errors: list[str] = []
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        return {"format": "fcpxml", "valid": False, "errors": [f"XML parse error: {exc}"], "checks": []}
    if root.tag != "fcpxml":
        errors.append(f"unexpected root element {root.tag}")
    else:
        checks.append("fcpxml root")
    if root.get("version") is None:
        errors.append("missing version attribute")
    else:
        checks.append(f"version {root.get('version')}")
    resources = root.find("resources")
    resource_ids = set()
    if resources is None:
        errors.append("missing resources element")
    else:
        for element in resources:
            if element.get("id"):
                resource_ids.add(element.get("id"))
        checks.append(f"{len(resource_ids)} resources")
    spines = root.findall(".//spine")
    if not spines:
        errors.append("missing spine")
    else:
        clip_elements = [child for spine in spines for child in list(spine)]
        if not clip_elements:
            errors.append("spine has no clips")
        else:
            checks.append(f"{len(clip_elements)} spine children")
            for child in clip_elements:
                ref = child.get("ref")
                if ref and resources is not None and ref not in resource_ids:
                    errors.append(f"unresolved resource ref {ref}")
    return {"format": "fcpxml", "valid": not errors, "errors": errors, "checks": checks}


def _validate_otio_structure(content: str, sequence, project: Project) -> dict:
    checks: list[str] = []
    errors: list[str] = []
    try:
        document = loads_strict(content)
    except ValueError as exc:
        return {"format": "otio", "valid": False, "errors": [str(exc)], "checks": []}
    if not isinstance(document, dict):
        return {"format": "otio", "valid": False, "errors": ["document is not an object"], "checks": []}
    schema = document.get("OTIO_SCHEMA")
    if not isinstance(schema, str) or not schema.startswith("Timeline.1"):
        errors.append("missing Timeline.1 schema")
    else:
        checks.append(schema)
    tracks = document.get("tracks")
    if not isinstance(tracks, dict) or not isinstance(tracks.get("children"), list):
        errors.append("timeline tracks are missing")
        return {"format": "otio", "valid": not errors, "errors": errors, "checks": checks}
    track_count = 0
    clip_count = 0
    for track in tracks["children"]:
        if not isinstance(track, dict) or not str(track.get("OTIO_SCHEMA", "")).startswith("Track.1"):
            errors.append("track child is not a Track.1 object")
            continue
        track_count += 1
        for child in track.get("children") or []:
            schema_value = str(child.get("OTIO_SCHEMA", "")) if isinstance(child, dict) else ""
            if schema_value.startswith("Clip.1"):
                clip_count += 1
                source_range = child.get("source_range")
                if isinstance(source_range, dict):
                    start = source_range.get("start_time", {})
                    duration = source_range.get("duration", {})
                    for label, value in (("start_time", start), ("duration", duration)):
                        rate = value.get("rate") if isinstance(value, dict) else None
                        if not isinstance(rate, (int, float)) or rate <= 0:
                            errors.append(f"clip {label} has invalid rate")
    if track_count == 0:
        errors.append("no tracks found")
    else:
        checks.append(f"{track_count} tracks")
    if clip_count == 0:
        errors.append("no clips found")
    else:
        checks.append(f"{clip_count} clips")
    return {"format": "otio", "valid": not errors, "errors": errors, "checks": checks}


def exchange_loss_audit(
    project: Project,
    *,
    sequence: str = "main",
    formats: tuple[str, ...] = ("edl", "fcpxml", "otio"),
    include_extensions: bool = False,
) -> dict:
    """Export NLE formats and audit the loss report with independent validators.

    OpenTimelineIO and NLE binaries are not required: structural checks parse
    the generated EDL/FCPXML/OTIO independently. External editor availability is
    reported so a caller can label the remaining external limitation.
    """
    from .interchange import export_interchange

    seq = project.sequence(sequence)
    report: dict[str, Any] = {"formats": {}}
    all_valid = True
    for fmt in formats:
        result = export_interchange(
            project,
            fmt,
            sequence,
            include_extensions=include_extensions,
            name=None,
        )
        content = result["content"]
        if fmt == "edl":
            structure = _validate_edl_structure(content, seq, project)
        elif fmt == "fcpxml":
            structure = _validate_fcpxml_structure(content, seq, project)
        elif fmt == "otio":
            structure = _validate_otio_structure(content, seq, project)
        else:
            raise ValueError(f"Unsupported exchange format: {fmt}")
        loss_errors = _validate_loss_report(result["loss_report"])
        loss_codes = sorted({item["code"] for item in result["losses"]})
        extension_present = {
            "edl": "* OSC EXTENSION:" in content,
            "fcpxml": "openscissors-extension:" in content,
            "otio": "openscissors_extension" in content,
        }[fmt]
        if include_extensions != extension_present:
            loss_errors.append("extension presence does not match include_extensions flag")
        if not include_extensions and any(
            item.get("preserved_by_extension") for item in result["losses"]
        ):
            loss_errors.append("loss report claims extension preservation without extensions")
        expected_losses: list[str] = []
        for sequence_obj in project.sequences:
            if sequence_obj.cues:
                expected_losses.append("captions.unsupported")
                break
        for dep_sequence in project.sequences:
            if any(clip.nested for track in dep_sequence.tracks for clip in track.clips):
                expected_losses.append("nested.sequence")
                break
        if any(asset.kind in ("solid", "card") for asset in project.assets):
            expected_losses.append("embedded.asset")
        missing_expected = sorted(set(expected_losses) - set(loss_codes))
        if missing_expected:
            loss_errors.append(
                "expected loss codes absent: " + ", ".join(missing_expected)
            )
        valid = structure["valid"] and not loss_errors
        all_valid = all_valid and valid
        report["formats"][fmt] = {
            "format": fmt,
            "valid": valid,
            "structure": structure,
            "loss_report_valid": not loss_errors,
            "loss_report_errors": loss_errors,
            "loss_count": result["loss_count"],
            "loss_codes": loss_codes,
            "loss_counts": result["loss_counts"],
            "has_unsupported": result["loss_report"]["has_unsupported"],
            "extensions": include_extensions,
        }
    nle_binaries = [
        name
        for name in ("kdenlive", "shotcut", "resolve", "davinci-resolve", "melt", "blender")
        if shutil.which(name)
    ]
    otio_installed = importlib.util.find_spec("opentimelineio") is not None
    limitations: list[str] = []
    if not nle_binaries:
        limitations.append("No NLE binary is installed; exchange was validated structurally, not by importing into an editor.")
    if not otio_installed:
        limitations.append("The OpenTimelineIO Python package is not installed; OTIO was validated by independent JSON schema checks.")
    return {
        "format": AUDIT_FORMAT,
        "ok": all_valid,
        "sequence": sequence,
        "revision": project.revision,
        "include_extensions": include_extensions,
        "formats": report["formats"],
        "external": {
            "nle_binaries": nle_binaries,
            "opentimelineio_installed": otio_installed,
            "limitations": limitations,
            "validator": "independent structural checks built into openscissors.handoff",
        },
    }


# ---------------------------------------------------------------------------
# CLI integration (register with the shared CLI from cli.py)


def _parse_key_values(items, *, label: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"{label} entries must be KEY=VALUE")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"{label} keys must not be empty")
        result[key] = value
    return result


def _load_json_argument(path: Path | None, expected: type):
    if path is None:
        return None
    value = loads_strict(Path(path).read_text(encoding="utf8"))
    if not isinstance(value, expected):
        raise ValueError(f"{path.name} must contain a JSON {expected.__name__}")
    return value


def add_commands(commands) -> None:
    parser = commands.add_parser(
        "handoff",
        help="Create, preflight, verify, relink and reseal portable handoff packages",
    )
    sub = parser.add_subparsers(dest="handoff_action", required=True)

    manifest_cmd = sub.add_parser("manifest", help="Write a portable handoff manifest")
    manifest_cmd.add_argument("output", nargs="?", type=Path)
    manifest_cmd.add_argument("--name")
    manifest_cmd.add_argument("--sequence", default="main")
    manifest_cmd.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    manifest_cmd.add_argument("--policy", action="append", default=[], metavar="ID=include|reference|freeze")
    manifest_cmd.add_argument("--default-policy", default="include", choices=POLICIES)
    manifest_cmd.add_argument("--extra-deps", type=Path, help="JSON list of extra dependencies")
    manifest_cmd.add_argument("--licenses", type=Path, help="JSON license mapping or list")
    manifest_cmd.add_argument("--allow-missing", action="store_true")
    manifest_cmd.add_argument("--overwrite", action="store_true")

    package_cmd = sub.add_parser("package", help="Build a handoff package directory or archive")
    package_cmd.add_argument("output", type=Path)
    package_cmd.add_argument("--name")
    package_cmd.add_argument("--sequence", default="main")
    package_cmd.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    package_cmd.add_argument("--policy", action="append", default=[], metavar="ID=include|reference|freeze")
    package_cmd.add_argument("--default-policy", default="include", choices=POLICIES)
    package_cmd.add_argument("--extra-deps", type=Path, help="JSON list of extra dependencies")
    package_cmd.add_argument("--licenses", type=Path, help="JSON license mapping or list")
    package_cmd.add_argument("--allow-missing", action="store_true")
    package_cmd.add_argument("--allow-non-redistributable", action="store_true")
    package_cmd.add_argument("--no-preview", action="store_true")
    package_cmd.add_argument("--preview-range", nargs=2, metavar=("START", "END"))
    package_cmd.add_argument("--archive", choices=["zip", "tar", "tar.gz", "tgz"])
    package_cmd.add_argument("--overwrite", action="store_true")

    verify_cmd = sub.add_parser("verify", help="Verify handoff package integrity and checksums")
    verify_cmd.add_argument("bundle", type=Path)
    verify_cmd.add_argument("--skip-unlisted", action="store_true")

    preflight_cmd = sub.add_parser("preflight", help="Run an offline preflight on a manifest or bundle")
    preflight_cmd.add_argument("target", type=Path)
    preflight_cmd.add_argument("--root", type=Path)
    preflight_cmd.add_argument("--search-root", action="append", default=[], type=Path)
    preflight_cmd.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    preflight_cmd.add_argument("--no-tools", action="store_true")
    preflight_cmd.add_argument("--strict-engine", action="store_true")

    relink_cmd = sub.add_parser("relink", help="Relink a directory handoff package")
    relink_cmd.add_argument("bundle", type=Path)
    relink_cmd.add_argument("--map", dest="mappings", action="append", default=[], metavar="OLD=NEW")
    relink_cmd.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    relink_cmd.add_argument("--search-root", action="append", default=[], type=Path)
    relink_cmd.add_argument("--no-write", action="store_true")
    relink_cmd.add_argument("--absolute", action="store_true")
    relink_cmd.add_argument("--copy", action="store_true")
    relink_cmd.add_argument("--replace", action="store_true")
    relink_cmd.add_argument("--require-online", action="store_true")

    reseal_cmd = sub.add_parser("reseal", help="Refresh checksums after editing a package project")
    reseal_cmd.add_argument("bundle", type=Path)

    edit_cmd = sub.add_parser("edit", help="Apply a JSON edit batch to a package project and reseal")
    edit_cmd.add_argument("bundle", type=Path)
    edit_cmd.add_argument("file", help="Batch path or - for stdin")
    edit_cmd.add_argument("--expected", type=int)

    audit_cmd = sub.add_parser("audit-exchange", help="Export NLE formats and independently audit loss reports")
    audit_cmd.add_argument("--sequence", default="main")
    audit_cmd.add_argument(
        "--formats", default="edl,fcpxml,otio", help="Comma-separated formats"
    )
    audit_cmd.add_argument("--extensions", action="store_true")


def execute(store, args) -> dict:
    from .edit import Batch

    action = getattr(args, "handoff_action", None) or getattr(args, "action", None)
    project = store.load()
    root = store.path.parent
    if action in ("manifest", "package"):
        selection = None
        if getattr(args, "window", None):
            seq = project.sequence(args.sequence)
            selection = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        policies = _parse_key_values(args.policy, label="--policy")
        extra_deps = _load_json_argument(getattr(args, "extra_deps", None), list) or []
        licenses = _load_json_argument(getattr(args, "licenses", None), (dict, list))
        if action == "manifest":
            manifest = create_handoff_manifest(
                project,
                root,
                sequence=args.sequence,
                selection=selection,
                name=args.name,
                policies=policies,
                default_policy=args.default_policy,
                dependencies=extra_deps,
                licenses=licenses,
                allow_missing=args.allow_missing,
                output=args.output,
                overwrite=args.overwrite,
            )
            return {
                "format": manifest["format"],
                "output": str(args.output) if args.output else None,
                "manifest": manifest,
            }
        preview_window = None
        if getattr(args, "preview_range", None):
            seq = project.sequence(args.sequence)
            preview_window = FrameRange(
                start=seq.resolve_time(args.preview_range[0]),
                end=seq.resolve_time(args.preview_range[1]),
            )
        return create_handoff_package(
            project,
            root,
            args.output,
            sequence=args.sequence,
            selection=selection,
            name=args.name,
            policies=policies,
            default_policy=args.default_policy,
            dependencies=extra_deps,
            licenses=licenses,
            preview=not args.no_preview,
            preview_window=preview_window,
            allow_missing=args.allow_missing,
            allow_non_redistributable=args.allow_non_redistributable,
            archive=args.archive,
            overwrite=args.overwrite,
        )
    if action == "verify":
        return verify_handoff(args.bundle, check_unlisted=not args.skip_unlisted)
    if action == "preflight":
        return preflight_handoff(
            args.target,
            root=args.root,
            search_roots=args.search_root,
            resolve=_parse_key_values(args.resolve, label="--resolve"),
            check_tools=not args.no_tools,
            strict_engine=args.strict_engine,
        )
    if action == "relink":
        return relink_handoff(
            args.bundle,
            args.mappings,
            resolve=_parse_key_values(args.resolve, label="--resolve"),
            search_roots=args.search_root,
            write=not args.no_write,
            relative=not args.absolute,
            copy=args.copy,
            replace=args.replace,
            require_online=args.require_online,
        )
    if action == "reseal":
        return reseal_handoff(args.bundle)
    if action == "edit":
        data = sys.stdin.read() if args.file == "-" else Path(args.file).read_bytes()
        operations = Batch.validate_json(data)
        return edit_handoff_project(args.bundle, *operations, expected=args.expected)
    if action == "audit-exchange":
        formats = tuple(part.strip() for part in args.formats.split(",") if part.strip())
        return exchange_loss_audit(
            project,
            sequence=args.sequence,
            formats=formats,
            include_extensions=args.extensions,
        )
    raise ValueError(f"Unknown handoff action: {action}")


# ---------------------------------------------------------------------------
# Standalone module entry point (used by rebuild.sh for offline preflight)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openscissors.handoff",
        description="Offline handoff preflight, verification and relink without the full CLI",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    pre = sub.add_parser("preflight")
    pre.add_argument("target", type=Path)
    pre.add_argument("--root", type=Path)
    pre.add_argument("--search-root", action="append", default=[], type=Path)
    pre.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    pre.add_argument("--no-tools", action="store_true")
    pre.add_argument("--strict-engine", action="store_true")
    ver = sub.add_parser("verify")
    ver.add_argument("bundle", type=Path)
    ver.add_argument("--skip-unlisted", action="store_true")
    res = sub.add_parser("reseal")
    res.add_argument("bundle", type=Path)
    rel = sub.add_parser("relink")
    rel.add_argument("bundle", type=Path)
    rel.add_argument("--map", dest="mappings", action="append", default=[], metavar="OLD=NEW")
    rel.add_argument("--resolve", action="append", default=[], metavar="KEY=PATH")
    rel.add_argument("--search-root", action="append", default=[], type=Path)
    rel.add_argument("--no-write", action="store_true")
    rel.add_argument("--absolute", action="store_true")
    rel.add_argument("--copy", action="store_true")
    rel.add_argument("--replace", action="store_true")
    rel.add_argument("--require-online", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "preflight":
            result = preflight_handoff(
                args.target,
                root=args.root,
                search_roots=args.search_root,
                resolve=_parse_key_values(args.resolve, label="--resolve"),
                check_tools=not args.no_tools,
                strict_engine=args.strict_engine,
            )
            sys.stdout.write(json_text(result))
            return 0 if result["ok"] else 1
        if args.action == "verify":
            result = verify_handoff(args.bundle, check_unlisted=not args.skip_unlisted)
            sys.stdout.write(json_text(result))
            return 0 if result["ok"] else 1
        if args.action == "reseal":
            sys.stdout.write(json_text(reseal_handoff(args.bundle)))
            return 0
        if args.action == "relink":
            result = relink_handoff(
                args.bundle,
                args.mappings,
                resolve=_parse_key_values(args.resolve, label="--resolve"),
                search_roots=args.search_root,
                write=not args.no_write,
                relative=not args.absolute,
                copy=args.copy,
                replace=args.replace,
                require_online=args.require_online,
            )
            sys.stdout.write(json_text(result))
            return 0 if result["ok"] else 1
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
