"""Pinned Remotion runtime diagnostics, trust, worker protocol and inventory.

Reading a project manifest, computing diagnostics or translating TSX never
executes project code. Worker execution is explicit, requires a trusted
fingerprint, a pinned user-provided runtime, and a fail-closed sandbox.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

REMOTION_VERSION = "4.0.549"
WORKER_PROTOCOL = "openscissors-remotion-worker/1"
INVENTORY_PATH = Path(__file__).with_name("remotion_inventory.json")
BUILTIN_WORKER = Path(__file__).with_name("sdk") / "remotion_worker.mjs"
TRUST_RELATIVE = Path(".osc") / "remotion-trust.json"
RUNTIME_CONFIG_RELATIVE = Path(".osc") / "remotion-runtime.json"
EXCLUDED_DIRS = {
    ".git",
    "node_modules",
    ".osc",
    "motion-media",
    "dist",
    "build",
    "out",
    "__pycache__",
}
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
PROPS_FILE_NAMES = ("input-props.json", "props.json")


class RemotionError(ValueError):
    """Base error for Remotion compatibility operations."""


class RemotionTrustError(RemotionError):
    def __init__(self, message: str, *, fingerprint: str, directory: str):
        super().__init__(message)
        self.fingerprint = fingerprint
        self.directory = directory


class RemotionRuntimeError(RemotionError):
    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class RemotionIsolationError(RemotionError):
    """No supported fail-closed sandbox is available for worker execution."""

    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class RemotionProtocolError(RemotionError):
    """The worker violated the line-delimited JSON protocol."""


class RemotionWorkerError(RemotionError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "worker_error",
        retryable: bool = False,
        events: list[dict[str, Any]] | None = None,
        stderr: str = "",
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.events = events or []
        self.stderr = stderr


class RemotionTimeoutError(RemotionWorkerError):
    pass


# ---------------------------------------------------------------------------
# Capability inventory


def load_inventory(*, refresh: bool = False) -> dict[str, Any]:
    cached = getattr(load_inventory, "_cache", None)
    if cached is not None and not refresh:
        return cached
    try:
        data = json.loads(
            INVENTORY_PATH.read_text(encoding="utf8"),
            parse_constant=_reject_json_constant,
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise RemotionError(f"Invalid Remotion inventory: {exc}") from exc
    validate_inventory(data)
    load_inventory._cache = data  # type: ignore[attr-defined]
    return data


def validate_inventory(data: dict[str, Any]) -> None:
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RemotionError("Unsupported Remotion inventory schema")
    release = data.get("pinned_release")
    if not isinstance(release, dict) or release.get("version") != REMOTION_VERSION:
        raise RemotionError("Inventory is not pinned to Remotion 4.0.549")
    families = data.get("families")
    surfaces = data.get("surfaces")
    items = data.get("items")
    statuses = data.get("evidence_status_values")
    if not isinstance(families, dict) or not isinstance(surfaces, list) or not isinstance(items, list):
        raise RemotionError("Inventory requires families, surfaces and items")
    if not isinstance(statuses, dict):
        raise RemotionError("Inventory requires evidence status definitions")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise RemotionError("Inventory items must be objects")
        required = (
            "id",
            "family",
            "surface",
            "name",
            "package",
            "version",
            "execution_mode",
            "test_project",
            "exercise",
            "editable_fields",
            "known_differences",
            "cost",
            "license",
            "evidence_status",
            "evidence",
            "coverage_claimed",
        )
        missing = [field for field in required if field not in item]
        if missing:
            raise RemotionError(f"Inventory item missing {missing}: {item.get('id')}")
        identifier = item["id"]
        if not isinstance(identifier, str) or identifier in seen:
            raise RemotionError(f"Duplicate or invalid inventory item id: {identifier}")
        seen.add(identifier)
        if item["family"] not in families:
            raise RemotionError(f"Unknown family {item['family']} for {identifier}")
        if item["surface"] not in surfaces:
            raise RemotionError(f"Unknown surface {item['surface']} for {identifier}")
        if item["version"] != REMOTION_VERSION:
            raise RemotionError(f"Item {identifier} is not pinned to {REMOTION_VERSION}")
        if item["execution_mode"] not in ("native", "managed", "frozen", "missing"):
            raise RemotionError(f"Invalid execution mode for {identifier}")
        if item["evidence_status"] not in statuses:
            raise RemotionError(f"Invalid evidence status for {identifier}")
        if item["execution_mode"] == "native" and item["evidence_status"] != "tested":
            raise RemotionError(f"Native item {identifier} is not evidence-tested")
        if item["coverage_claimed"] and not (
            item["execution_mode"] == "native" and item["evidence_status"] == "tested"
        ):
            raise RemotionError(
                f"Item {identifier} cannot claim coverage without a native pass"
            )
        if item["coverage_claimed"] and not item["test_project"]:
            raise RemotionError(f"Claimed item {identifier} needs a test project")
        if item["execution_mode"] == "frozen" and item["coverage_claimed"]:
            raise RemotionError(f"Frozen item {identifier} is fallback only")
    counts = inventory_counts(data)
    embedded = data.get("counts")
    if embedded != counts:
        raise RemotionError(f"Inventory counts are stale: {embedded} != {counts}")


def inventory_counts(inventory: dict[str, Any] | None = None) -> dict[str, int]:
    data = inventory if inventory is not None else load_inventory()
    counter = Counter(item["execution_mode"] for item in data["items"])
    return {
        "native": counter.get("native", 0),
        "managed": counter.get("managed", 0),
        "frozen": counter.get("frozen", 0),
        "missing": counter.get("missing", 0),
        "total": len(data["items"]),
    }


def inventory_query(
    *,
    family: str | None = None,
    surface: str | None = None,
    execution_mode: str | None = None,
    evidence_status: str | None = None,
    coverage_claimed: bool | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    result = []
    needle = search.lower() if search else None
    for item in load_inventory()["items"]:
        if family is not None and item["family"] != family:
            continue
        if surface is not None and item["surface"] != surface:
            continue
        if execution_mode is not None and item["execution_mode"] != execution_mode:
            continue
        if evidence_status is not None and item["evidence_status"] != evidence_status:
            continue
        if coverage_claimed is not None and bool(item["coverage_claimed"]) != coverage_claimed:
            continue
        if needle is not None:
            haystack = " ".join(
                str(item.get(key, ""))
                for key in ("id", "name", "package", "native_equivalent", "exercise")
            ).lower()
            if needle not in haystack:
                continue
        result.append(item)
    return result


def inventory_report() -> dict[str, Any]:
    inventory = load_inventory()
    items = inventory["items"]
    counts = inventory_counts(inventory)
    by_family = {
        family: dict(Counter(item["execution_mode"] for item in items if item["family"] == family))
        for family in inventory["families"]
    }
    by_surface = {
        surface: sum(1 for item in items if item["surface"] == surface)
        for surface in inventory["surfaces"]
    }
    claimed = [item["id"] for item in items if item["coverage_claimed"]]
    fallback = [item["id"] for item in items if item.get("fallback_verified")]
    return {
        "inventory_id": inventory["inventory_id"],
        "pinned_release": inventory["pinned_release"],
        "counts": counts,
        "by_family": by_family,
        "by_surface": by_surface,
        "claimed_native_items": claimed,
        "fallback_verified_items": fallback,
        "managed_items_exercised_upstream": [],
        "exclusions": inventory["exclusions"],
        "items": items,
    }


# ---------------------------------------------------------------------------
# Project preservation, fingerprints and explicit trust


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Non-finite JSON constant is forbidden: {value}")


def _safe_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf8"), parse_constant=_reject_json_constant)


def _safe_entry(directory: Path, entry: str) -> Path:
    if not isinstance(entry, str) or not entry or Path(entry).is_absolute():
        raise RemotionError("Entry must be a relative path inside the project")
    candidate = (directory / entry).resolve()
    root = directory.resolve()
    if not candidate.is_relative_to(root):
        raise RemotionError("Entry escapes the project directory")
    if not candidate.is_file():
        raise RemotionError(f"Missing Remotion entry: {entry}")
    return candidate


def project_files(directory: Path | str, entry: str = "index.tsx") -> list[dict[str, Any]]:
    """Deterministic content hashes of originals, excluding dependencies and caches."""
    root = Path(directory).resolve(strict=True)
    if not root.is_dir():
        raise RemotionError(f"Project directory does not exist: {root}")
    _safe_entry(root, entry)
    records: list[dict[str, Any]] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(
            name for name in dirs if name not in EXCLUDED_DIRS and not (current_path / name).is_symlink()
        )
        for name in sorted(files):
            path = current_path / name
            if path.is_symlink():
                resolved = path.resolve()
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    raise RemotionError(f"Refusing symlink escaping project: {path.relative_to(root)}")
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            records.append(
                {
                    "path": relative,
                    "size": path.stat().st_size,
                    "sha256": digest.hexdigest(),
                }
            )
    return sorted(records, key=lambda item: item["path"])


def project_fingerprint(directory: Path | str, entry: str = "index.tsx") -> str:
    digest = hashlib.sha256()
    digest.update(b"openscissors-remotion-project-v1\0")
    for record in project_files(directory, entry):
        digest.update(record["path"].encode("utf8"))
        digest.update(b"\0")
        digest.update(str(record["size"]).encode("ascii"))
        digest.update(b"\0")
        digest.update(record["sha256"].encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def read_editable_props(path: Path | str) -> dict[str, Any]:
    data = _safe_json(Path(path))
    if not isinstance(data, dict):
        raise RemotionError("Remotion input props must be a JSON object")
    return data


def inspect_project(
    directory: Path | str,
    entry: str = "index.tsx",
    *,
    props: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read original project metadata and hashes without running any code."""
    root = Path(directory).resolve(strict=True)
    entry_path = _safe_entry(root, entry)
    package_path = root / "package.json"
    package: dict[str, Any] | None = None
    package_error: str | None = None
    if package_path.is_file():
        try:
            loaded = _safe_json(package_path)
            package = loaded if isinstance(loaded, dict) else None
            if package is None:
                package_error = "package.json must be an object"
        except (OSError, ValueError) as exc:
            package_error = str(exc)
    lockfiles = [
        name
        for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
        if (root / name).is_file()
    ]
    editable_props = dict(props or {})
    props_sources = []
    for name in PROPS_FILE_NAMES:
        candidate = root / name
        if candidate.is_file():
            props_sources.append({"path": name, "props": read_editable_props(candidate)})
            if props is None:
                editable_props = dict(props_sources[-1]["props"])
    files = project_files(root, entry)
    return {
        "directory": str(root),
        "entry": entry,
        "entry_sha256": hashlib.sha256(entry_path.read_bytes()).hexdigest(),
        "package": package,
        "package_error": package_error,
        "lockfiles": lockfiles,
        "props_files": [item["path"] for item in props_sources],
        "editable_props": editable_props,
        "source_fingerprint": project_fingerprint(root, entry),
        "files": files,
        "execution": "none",
        "originals_modified": False,
        "pinned_version": REMOTION_VERSION,
    }


def _trust_path(directory: Path) -> Path:
    return directory / TRUST_RELATIVE


def _trust_records(directory: Path) -> list[dict[str, Any]]:
    path = _trust_path(directory)
    if not path.is_file():
        return []
    try:
        data = _safe_json(path)
    except (OSError, ValueError) as exc:
        raise RemotionError(f"Invalid trust store: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RemotionError("Unsupported trust store schema")
    records = data.get("trusted", [])
    if not isinstance(records, list):
        raise RemotionError("Invalid trust store entries")
    return records


def is_trusted(
    directory: Path | str,
    *,
    entry: str = "index.tsx",
    trusted_fingerprint: str | None = None,
) -> bool:
    root = Path(directory).resolve(strict=True)
    current = project_fingerprint(root, entry)
    if trusted_fingerprint is not None:
        return trusted_fingerprint == current
    return any(
        isinstance(record, dict)
        and record.get("fingerprint") == current
        and record.get("entry") == entry
        for record in _trust_records(root)
    )


def trust_project(directory: Path | str, entry: str = "index.tsx") -> dict[str, Any]:
    root = Path(directory).resolve(strict=True)
    fingerprint = project_fingerprint(root, entry)
    records = [
        record
        for record in _trust_records(root)
        if not (record.get("entry") == entry and record.get("fingerprint") == fingerprint)
    ]
    record = {
        "fingerprint": fingerprint,
        "entry": entry,
        "version": REMOTION_VERSION,
    }
    records.append(record)
    path = _trust_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"schema_version": 1, "trusted": records}, sort_keys=True, separators=(",", ":")),
        encoding="utf8",
    )
    os.replace(temporary, path)
    return {"directory": str(root), "entry": entry, **record, "trusted": True}


def revoke_trust(
    directory: Path | str, *, entry: str = "index.tsx", fingerprint: str | None = None
) -> dict[str, Any]:
    root = Path(directory).resolve(strict=True)
    records = _trust_records(root)
    target = fingerprint or project_fingerprint(root, entry)
    remaining = [
        record
        for record in records
        if not (record.get("fingerprint") == target and (fingerprint is not None or record.get("entry") == entry))
    ]
    path = _trust_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "trusted": remaining}, sort_keys=True, separators=(",", ":")),
        encoding="utf8",
    )
    return {"directory": str(root), "removed": len(records) - len(remaining), "fingerprint": target}


def require_trust(
    directory: Path | str,
    *,
    entry: str = "index.tsx",
    trusted_fingerprint: str | None = None,
    trust_store: bool = True,
) -> str:
    root = Path(directory).resolve(strict=True)
    current = project_fingerprint(root, entry)
    if trusted_fingerprint is not None:
        if trusted_fingerprint != current:
            raise RemotionTrustError(
                "Trusted fingerprint does not match the current project source",
                fingerprint=current,
                directory=str(root),
            )
        return current
    if trust_store and is_trusted(root, entry=entry):
        return current
    raise RemotionTrustError(
        "Untrusted Remotion project: explicit trust is required before discovery or render "
        f"(entry={entry}, fingerprint={current})",
        fingerprint=current,
        directory=str(root),
    )


# ---------------------------------------------------------------------------
# Runtime configuration, diagnostics and explicit installation


def _runtime_config_path(directory: Path) -> Path:
    return directory / RUNTIME_CONFIG_RELATIVE


def load_runtime_config(directory: Path | str) -> dict[str, Any] | None:
    root = Path(directory).resolve()
    path = _runtime_config_path(root)
    if not path.is_file():
        return None
    try:
        data = _safe_json(path)
    except (OSError, ValueError) as exc:
        raise RemotionRuntimeError(f"Invalid runtime config: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RemotionRuntimeError("Unsupported runtime config schema")
    return data


def _pinned_runtime_checks(runtime_root: Path) -> dict[str, Any]:
    remotion_pkg = runtime_root / "node_modules" / "remotion" / "package.json"
    cli_pkg = runtime_root / "node_modules" / "@remotion" / "cli" / "package.json"
    cli_entry = runtime_root / "node_modules" / "@remotion" / "cli" / "remotion-cli.js"
    result: dict[str, Any] = {
        "root": str(runtime_root),
        "remotion_present": remotion_pkg.is_file(),
        "remotion_version": None,
        "cli_present": cli_pkg.is_file(),
        "cli_version": None,
        "cli_entry_present": cli_entry.is_file(),
        "pinned_ok": False,
        "errors": [],
    }
    for name, path in (("remotion", remotion_pkg), ("@remotion/cli", cli_pkg)):
        if not path.is_file():
            continue
        try:
            data = _safe_json(path)
            version = data.get("version") if isinstance(data, dict) else None
        except (OSError, ValueError) as exc:
            result["errors"].append(f"{name} package metadata unreadable: {exc}")
            continue
        if name == "remotion":
            result["remotion_version"] = version
        else:
            result["cli_version"] = version
    if result["remotion_version"] != REMOTION_VERSION:
        result["errors"].append(
            f"installed remotion version must be {REMOTION_VERSION}, found {result['remotion_version']}"
        )
    if result["cli_version"] != REMOTION_VERSION:
        result["errors"].append(
            f"installed @remotion/cli version must be {REMOTION_VERSION}, found {result['cli_version']}"
        )
    if not result["cli_entry_present"]:
        result["errors"].append("node_modules/@remotion/cli/remotion-cli.js is missing")
    result["pinned_ok"] = (
        result["remotion_version"] == REMOTION_VERSION
        and result["cli_version"] == REMOTION_VERSION
        and result["cli_entry_present"]
    )
    return result


def use_runtime(
    directory: Path | str,
    runtime_dir: Path | str,
    *,
    browser: Path | str | None = None,
    node: Path | str | None = None,
) -> dict[str, Any]:
    """Persist an explicit user-provided pinned runtime; never installs anything."""
    root = Path(directory).resolve(strict=True)
    if not root.is_dir():
        raise RemotionRuntimeError(f"Project directory does not exist: {root}")
    runtime = Path(runtime_dir).resolve(strict=True)
    if not runtime.is_dir():
        raise RemotionRuntimeError(f"Runtime directory does not exist: {runtime}")
    checks = _pinned_runtime_checks(runtime)
    if not checks["pinned_ok"]:
        raise RemotionRuntimeError(
            "User-provided runtime is not pinned to Remotion 4.0.549: "
            + "; ".join(checks["errors"]),
            diagnostics={"runtime": checks},
        )
    browser_value = None
    if browser is not None:
        browser_path = Path(browser).resolve()
        if not browser_path.is_file():
            raise RemotionRuntimeError(f"Browser executable does not exist: {browser_path}")
        browser_value = str(browser_path)
    node_value = None
    if node is not None:
        node_path = Path(node).resolve()
        if not node_path.is_file():
            raise RemotionRuntimeError(f"Node executable does not exist: {node_path}")
        node_value = str(node_path)
    config = {
        "schema_version": 1,
        "runtime_dir": str(runtime),
        "browser": browser_value,
        "node": node_value,
        "pinned_version": REMOTION_VERSION,
        "installed_by_openscissors": False,
    }
    path = _runtime_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, sort_keys=True, separators=(",", ":")), encoding="utf8")
    os.replace(temporary, path)
    return {"project": str(root), **config, "runtime": checks}


def clear_runtime_config(directory: Path | str) -> dict[str, Any]:
    root = Path(directory).resolve(strict=True)
    path = _runtime_config_path(root)
    existed = path.is_file()
    if existed:
        path.unlink()
    return {"project": str(root), "removed": existed}


def _declared_remotion(package: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(package, dict):
        return {}
    result: dict[str, str] = {}
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        values = package.get(section)
        if not isinstance(values, dict):
            continue
        for name, version in values.items():
            if isinstance(name, str) and (name == "remotion" or name.startswith("@remotion/")):
                if isinstance(version, str):
                    result[name] = version
    return result


def _lockfile_reports(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    reports: list[dict[str, Any]] = []
    warnings: list[str] = []
    package_lock = root / "package-lock.json"
    if package_lock.is_file():
        report: dict[str, Any] = {"name": "package-lock.json", "present": True, "pinned_detected": False}
        try:
            data = _safe_json(package_lock)
            packages = data.get("packages", {}) if isinstance(data, dict) else {}
            remotion = packages.get("node_modules/remotion", {}) if isinstance(packages, dict) else {}
            cli = packages.get("node_modules/@remotion/cli", {}) if isinstance(packages, dict) else {}
            versions = {
                "remotion": remotion.get("version") if isinstance(remotion, dict) else None,
                "@remotion/cli": cli.get("version") if isinstance(cli, dict) else None,
            }
            report["versions"] = versions
            report["pinned_detected"] = all(
                version == REMOTION_VERSION for version in versions.values()
            )
            if not report["pinned_detected"]:
                warnings.append("package-lock.json does not pin remotion and @remotion/cli to 4.0.549")
        except (OSError, ValueError) as exc:
            report["error"] = str(exc)
            warnings.append(f"package-lock.json is unreadable: {exc}")
        reports.append(report)
    for name in ("yarn.lock", "pnpm-lock.yaml"):
        path = root / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf8", errors="replace")
        pinned = bool(
            re.search(r"remotion@(?:npm:)?4\.0\.549\b", text)
            or re.search(r"[\"']?remotion[\"']?\s*[:@].{0,80}4\.0\.549", text)
            or f"remotion@{REMOTION_VERSION}" in text
        )
        reports.append({"name": name, "present": True, "pinned_detected": pinned})
        if not pinned:
            warnings.append(f"{name} does not show a pinned {REMOTION_VERSION} entry")
    if not reports:
        warnings.append("No lockfile found; package.json pins are still checked")
    return reports, warnings


def _runtime_config_safe(root: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return load_runtime_config(root), None
    except RemotionRuntimeError as exc:
        return None, str(exc)


def _node_report(node_value: str | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    raw = node_value or os.environ.get("REMOTION_NODE") or shutil.which("node")
    if not raw:
        return {"path": None, "version": None, "ok": False, "error": "Node.js executable not found"}
    resolved = shutil.which(raw) or raw
    path = Path(resolved)
    if not path.is_file():
        return {"path": str(path), "version": None, "ok": False, "error": "Node.js executable does not exist"}
    try:
        completed = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env or {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"path": str(path), "version": None, "ok": False, "error": str(exc)}
    version = completed.stdout.strip()
    if completed.returncode != 0 or not version.startswith("v"):
        return {
            "path": str(path),
            "version": version or None,
            "ok": False,
            "error": (completed.stderr or "node --version failed").strip(),
        }
    return {"path": str(path), "version": version, "ok": True, "error": None}


def _browser_report(browser_value: str | None) -> dict[str, Any]:
    if browser_value:
        path = Path(browser_value)
        if not path.is_absolute():
            found = shutil.which(browser_value)
            path = Path(found) if found else path
        return {
            "path": str(path.resolve()) if path.exists() else str(path),
            "exists": path.is_file(),
            "source": "explicit",
        }
    configured = os.environ.get("REMOTION_BROWSER_EXECUTABLE")
    if configured:
        path = Path(configured).resolve()
        return {"path": str(path), "exists": path.is_file(), "source": "environment"}
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return {"path": found, "exists": True, "source": "path"}
    return {"path": None, "exists": False, "source": "none"}


def runtime_diagnostics(
    directory: Path | str,
    *,
    entry: str = "index.tsx",
    runtime_dir: Path | str | None = None,
    browser: Path | str | None = None,
    node: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect pinned runtime state without executing project scripts or builders."""
    root = Path(directory).resolve(strict=True)
    if not root.is_dir():
        raise RemotionError(f"Project directory does not exist: {root}")
    blockers: list[str] = []
    warnings: list[str] = []
    try:
        _safe_entry(root, entry)
    except RemotionError as exc:
        blockers.append(str(exc))
    package_path = root / "package.json"
    package: dict[str, Any] | None = None
    if not package_path.is_file():
        blockers.append("package.json is missing")
    else:
        try:
            loaded = _safe_json(package_path)
            if isinstance(loaded, dict):
                package = loaded
            else:
                blockers.append("package.json must contain a JSON object")
        except (OSError, ValueError) as exc:
            blockers.append(f"package.json is unreadable: {exc}")
    declared = _declared_remotion(package)
    declared_pin_ok = (
        declared.get("remotion") == REMOTION_VERSION
        and declared.get("@remotion/cli") == REMOTION_VERSION
    )
    if not declared_pin_ok:
        blockers.append(
            "package.json must pin remotion and @remotion/cli to exact version 4.0.549"
        )
    mismatched = sorted(
        name
        for name, version in declared.items()
        if version != REMOTION_VERSION
    )
    if mismatched:
        blockers.append("declared Remotion packages differ from 4.0.549: " + ", ".join(mismatched))
    lockfiles, lock_warnings = _lockfile_reports(root)
    warnings.extend(lock_warnings)

    config, config_error = _runtime_config_safe(root)
    if config_error:
        blockers.append(config_error)
    if runtime_dir is not None:
        runtime_root = Path(runtime_dir).resolve()
        runtime_source = "explicit"
    elif config is not None and config.get("runtime_dir"):
        runtime_root = Path(str(config["runtime_dir"])).resolve()
        runtime_source = "configured"
    else:
        runtime_root = root
        runtime_source = "project"
    if not runtime_root.is_dir():
        installed = {
            "root": str(runtime_root),
            "remotion_present": False,
            "remotion_version": None,
            "cli_present": False,
            "cli_version": None,
            "cli_entry_present": False,
            "pinned_ok": False,
            "errors": ["runtime directory does not exist"],
        }
        blockers.append(f"runtime directory does not exist: {runtime_root}")
    else:
        installed = _pinned_runtime_checks(runtime_root)
        blockers.extend(installed["errors"])
    installed["source"] = runtime_source

    browser_value = browser
    if browser_value is None and config is not None:
        browser_value = config.get("browser")
    browser_info = _browser_report(browser_value)
    if not browser_info["exists"]:
        blockers.append("no browser executable is configured or found on PATH")

    node_value = node
    if node_value is None and config is not None and config.get("node"):
        node_value = config["node"]
    node_info = _node_report(node_value)
    if not node_info["ok"]:
        blockers.append(node_info["error"] or "Node.js is unavailable")

    fingerprint = None
    try:
        fingerprint = project_fingerprint(root, entry)
    except (RemotionError, OSError) as exc:
        warnings.append(f"fingerprint unavailable: {exc}")

    ready = not blockers
    return {
        "expected_version": REMOTION_VERSION,
        "pinned_version": REMOTION_VERSION,
        "project": str(root),
        "entry": entry,
        "project_ready": (root / entry).is_file(),
        "declared": declared,
        "declared_pin_ok": declared_pin_ok,
        "declared_mismatched": mismatched,
        "lockfiles": lockfiles,
        "runtime": {
            "dir": str(runtime_root),
            "source": runtime_source,
            "pinned_version": REMOTION_VERSION,
            "pinned_ok": installed["pinned_ok"],
            "remotion_version": installed["remotion_version"],
            "cli_version": installed["cli_version"],
            "cli_entry_present": installed["cli_entry_present"],
        },
        "installed": installed,
        "node": node_info,
        "browser": browser_info,
        "configured_runtime": config,
        "ready": ready,
        "blockers": blockers,
        "warnings": warnings,
        "source_fingerprint": fingerprint,
        "policy": {
            "trust": "explicit-fingerprint-required",
            "network": "deny",
            "secrets": "scrubbed",
            "working_directory": "isolated",
            "auto_install": False,
        },
    }


def _package_manager(root: Path, requested: str | None) -> str:
    if requested:
        if requested not in ("npm", "pnpm", "yarn"):
            raise RemotionError("package_manager must be npm, pnpm or yarn")
        return requested
    if (root / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (root / "yarn.lock").is_file():
        return "yarn"
    return "npm"


def install_plan(
    directory: Path | str,
    *,
    entry: str = "index.tsx",
    package_manager: str | None = None,
    browser: Path | str | None = None,
) -> dict[str, Any]:
    """Return an explicit installation plan without executing anything."""
    root = Path(directory).resolve(strict=True)
    blockers: list[str] = []
    package_path = root / "package.json"
    package = None
    if not package_path.is_file():
        blockers.append("package.json is missing")
    else:
        try:
            loaded = _safe_json(package_path)
            package = loaded if isinstance(loaded, dict) else None
            if package is None:
                blockers.append("package.json must contain a JSON object")
        except (OSError, ValueError) as exc:
            blockers.append(f"package.json is unreadable: {exc}")
    declared = _declared_remotion(package)
    if declared.get("remotion") != REMOTION_VERSION or declared.get("@remotion/cli") != REMOTION_VERSION:
        blockers.append("package.json must pin remotion and @remotion/cli to 4.0.549 before install")
    manager = _package_manager(root, package_manager)
    if manager == "npm":
        executable = shutil.which("npm")
        command = [executable or "npm", "install", "--ignore-scripts", "--no-audit", "--no-fund"]
    elif manager == "pnpm":
        executable = shutil.which("pnpm")
        command = [executable or "pnpm", "install", "--ignore-scripts"]
    else:
        executable = shutil.which("yarn")
        command = [executable or "yarn", "install", "--ignore-scripts", "--non-interactive"]
    if executable is None:
        blockers.append(f"{manager} executable is not available on PATH")
    return {
        "ok": not blockers,
        "directory": str(root),
        "entry": entry,
        "pinned_version": REMOTION_VERSION,
        "package_manager": manager,
        "command": command,
        "executable": executable,
        "executes_automatically": False,
        "executed": False,
        "requires_network": True,
        "uses_ignore_scripts": True,
        "browser": str(Path(browser).resolve()) if browser is not None else None,
        "browser_note": "No browser is downloaded by this plan; pass an explicit browser or let the pinned runtime provision one.",
        "blockers": blockers,
        "note": "Installation is opt-in and never triggered by opening a project, reading a manifest or running diagnostics.",
    }


def _install_env(temp_root: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": temp_root,
        "TMPDIR": temp_root,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "NPM_CONFIG_CACHE": str(Path(temp_root) / "npm-cache"),
    }


def install_runtime(
    directory: Path | str,
    *,
    entry: str = "index.tsx",
    package_manager: str | None = None,
    browser: Path | str | None = None,
    execute: bool = False,
    confirm: bool = False,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """Run an explicit pinned install only when both execute and confirm are true."""
    plan = install_plan(
        directory, entry=entry, package_manager=package_manager, browser=browser
    )
    if not execute or not confirm:
        return {
            **plan,
            "executed": False,
            "reason": "Pass execute=True and confirm=True to run the explicit install command.",
        }
    if not plan["ok"]:
        raise RemotionRuntimeError("Install plan is blocked: " + "; ".join(plan["blockers"]))
    with tempfile.TemporaryDirectory(prefix="osc-remotion-install-") as temporary:
        try:
            completed = subprocess.run(
                plan["command"],
                cwd=plan["directory"],
                env=_install_env(temporary),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RemotionRuntimeError(f"Explicit install failed to start: {exc}") from exc
    if completed.returncode != 0:
        raise RemotionRuntimeError(
            "Explicit install failed: " + (completed.stderr or completed.stdout)[-2000:]
        )
    return {
        **plan,
        "executed": True,
        "returncode": completed.returncode,
        "stdout_tail": completed.stdout[-1000:],
        "stderr_tail": completed.stderr[-1000:],
        "diagnostics": runtime_diagnostics(
            directory, entry=entry, browser=browser
        ),
    }


# ---------------------------------------------------------------------------
# Worker protocol and sandbox


_REQUEST_KEYS = {
    "kind",
    "entry",
    "composition",
    "props",
    "output_name",
    "codec",
    "pixel_format",
    "transparent",
    "muted",
    "frame_range",
    "idempotency_key",
    "probe",
}


def _validate_json_tree(value: Any, path: str = "request") -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RemotionProtocolError(f"Non-finite number in {path}")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RemotionProtocolError(f"Non-string key in {path}")
            _validate_json_tree(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _validate_json_tree(item, f"{path}[{index}]")
    elif value is not None and not isinstance(value, (str, int, bool)):
        raise RemotionProtocolError(f"Unsupported JSON value in {path}: {type(value).__name__}")


def validate_worker_request(request: dict[str, Any]) -> None:
    if not isinstance(request, dict):
        raise RemotionProtocolError("Worker request must be a JSON object")
    unknown = sorted(set(request) - _REQUEST_KEYS)
    if unknown:
        raise RemotionProtocolError(f"Unknown worker request fields: {unknown}")
    kind = request.get("kind")
    if kind not in ("discover", "render", "probe"):
        raise RemotionProtocolError(f"Unknown worker request kind: {kind!r}")
    entry = request.get("entry", "index.tsx")
    if (
        not isinstance(entry, str)
        or not entry
        or Path(entry).is_absolute()
        or ".." in Path(entry).parts
    ):
        raise RemotionProtocolError("Worker entry must be a safe relative path")
    props = request.get("props", {})
    if not isinstance(props, dict):
        raise RemotionProtocolError("Worker props must be an object")
    if kind == "render":
        composition = request.get("composition")
        if not isinstance(composition, str) or not composition:
            raise RemotionProtocolError("Render request requires a composition id")
        output_name = request.get("output_name")
        if not isinstance(output_name, str) or not SAFE_NAME.match(output_name):
            raise RemotionProtocolError("Render output_name must be a safe filename")
        frame_range = request.get("frame_range")
        if frame_range is not None:
            if (
                not isinstance(frame_range, (list, tuple))
                or len(frame_range) != 2
                or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in frame_range)
                or frame_range[0] >= frame_range[1]
            ):
                raise RemotionProtocolError("frame_range must be a nonempty [start, end) integer pair")
    try:
        json.dumps(request, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise RemotionProtocolError(f"Worker request is not valid JSON: {exc}") from exc
    _validate_json_tree(request)


def _bwrap_works() -> bool:
    executable = shutil.which("bwrap")
    if not executable:
        return False
    try:
        probe = subprocess.run(
            [executable, "--ro-bind", "/", "/", "--proc", "/proc", "--unshare-net", "/bin/true"],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _unshare_works() -> bool:
    executable = shutil.which("unshare")
    if not executable:
        return False
    try:
        probe = subprocess.run([executable, "-rn", "true"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def isolation_backends() -> list[str]:
    backends = []
    if _bwrap_works():
        backends.append("bubblewrap")
    if _unshare_works():
        backends.append("unshare-net")
    return backends


ISOLATION_MODES = ("strict", "network")
_ISOLATION_CAPABILITIES: dict[str, dict[str, Any]] = {
    "bubblewrap": {
        "strict": True,
        "network": "deny",
        "filesystem": "read-only",
        "description": (
            "bubblewrap read-only system/project/runtime bind mounts, private /tmp, "
            "PID and network namespaces"
        ),
    },
    "unshare-net": {
        "strict": False,
        "network": "deny",
        "filesystem": "host-visible",
        "description": (
            "unshare -rn network namespace with a scrubbed environment and isolated "
            "work directory; project and runtime remain visible at host paths"
        ),
    },
}


def _backend_detection() -> dict[str, dict[str, Any]]:
    detected: dict[str, dict[str, Any]] = {}
    probes = (
        ("bubblewrap", "bwrap", _bwrap_works),
        ("unshare-net", "unshare", _unshare_works),
    )
    for name, executable_name, probe in probes:
        executable = shutil.which(executable_name)
        if executable is None:
            detected[name] = {
                "available": False,
                "executable": None,
                "reason": f"{executable_name} executable not found on PATH",
            }
            continue
        try:
            available = bool(probe())
        except (OSError, subprocess.SubprocessError):
            available = False
        detected[name] = {
            "available": available,
            "executable": executable,
            "reason": (
                "available"
                if available
                else f"{executable_name} capability probe failed "
                "(namespaces or mount privileges unavailable)"
            ),
        }
    return detected


def sandbox_diagnostics(*, required: str = "strict") -> dict[str, Any]:
    """Report sandbox capabilities without executing project or worker code.

    ``strict`` requires bubblewrap's filesystem and network confinement.
    ``network`` accepts the reduced ``unshare-net`` backend explicitly and
    reports its host-visible filesystem honestly. No backend broadens
    permissions implicitly: an unavailable requirement fails closed.
    """
    if required not in ISOLATION_MODES:
        raise ValueError(
            f"Unknown isolation mode {required!r}; expected one of {', '.join(ISOLATION_MODES)}"
        )
    reported = list(isolation_backends())
    detected = _backend_detection()
    available = [name for name in ("bubblewrap", "unshare-net") if name in reported]
    backends = []
    for name in ("bubblewrap", "unshare-net"):
        capability = _ISOLATION_CAPABILITIES[name]
        detection = detected[name]
        selected_available = name in available
        if selected_available:
            reason = "available"
        elif detection["available"]:
            reason = "excluded by isolation_backends()"
        else:
            reason = detection["reason"]
        backends.append(
            {
                "name": name,
                "available": selected_available,
                "detected": detection["available"],
                "executable": detection["executable"],
                "strict": capability["strict"],
                "network": capability["network"],
                "filesystem": capability["filesystem"],
                "description": capability["description"],
                "reason": reason,
            }
        )
    preference = (
        ("bubblewrap",) if required == "strict" else ("bubblewrap", "unshare-net")
    )
    selected = next((name for name in preference if name in available), None)
    blockers: list[str] = []
    if selected is None:
        if not available:
            blockers.append(
                "No supported network/file sandbox is available "
                "(need bubblewrap or unshare -rn)"
            )
        else:
            blockers.append(
                "Strict isolation requires bubblewrap; available backends are "
                "network-only: " + ", ".join(available)
            )
    if selected is None:
        level = None
    elif selected == "bubblewrap":
        level = "strict"
    else:
        level = "network"
    return {
        "schema_version": 1,
        "required": required,
        "available": available,
        "selected": selected,
        "level": level,
        "strict_available": "bubblewrap" in available,
        "blockers": blockers,
        "backends": backends,
    }


def _clean_env(home: str, tmp: str, node_dir: str) -> dict[str, str]:
    return {
        "PATH": f"{node_dir}:/usr/bin:/bin",
        "HOME": home,
        "TMPDIR": tmp,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
    }


def _node_mapping(node_path: Path) -> tuple[str, tuple[str, str] | None]:
    resolved = node_path.resolve()
    text = str(resolved)
    for prefix in ("/usr/", "/bin/"):
        if text.startswith(prefix):
            return text, None
    root = resolved.parents[1]
    relative = resolved.relative_to(root).as_posix()
    return f"/node/{relative}", (str(root), "/node")


def _build_bwrap(
    node_path: Path,
    project: Path,
    runtime: Path,
    workdir: Path,
    script_in_sandbox: str,
    worker_args: tuple[str, ...],
) -> tuple[list[str], dict[str, str], dict[str, str], str]:
    bwrap = shutil.which("bwrap")
    assert bwrap
    args: list[str] = [bwrap]
    for target in ("/usr", "/lib", "/lib64", "/bin", "/sbin"):
        if Path(target).exists():
            args += ["--ro-bind", target, target]
    for target in ("/etc/ld.so.cache", "/etc/alternatives", "/etc/localtime"):
        if Path(target).exists():
            args += ["--ro-bind", target, target]
    sandbox_node, node_bind = _node_mapping(node_path)
    if node_bind is not None:
        args += ["--ro-bind", node_bind[0], node_bind[1]]
    args += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(project),
        "/project",
    ]
    if runtime.resolve() == project.resolve():
        runtime_mapped = "/project"
    elif runtime.resolve().is_relative_to(project.resolve()):
        runtime_mapped = "/project/" + runtime.resolve().relative_to(project.resolve()).as_posix()
    else:
        args += ["--ro-bind", str(runtime), "/runtime"]
        runtime_mapped = "/runtime"
    args += [
        "--bind",
        str(workdir),
        "/work",
        "--unshare-net",
        "--unshare-pid",
        "--die-with-parent",
        "--clearenv",
        "--setenv",
        "PATH",
        "/node/bin:/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/work/home",
        "--setenv",
        "TMPDIR",
        "/work/tmp",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "LC_ALL",
        "C.UTF-8",
        "--setenv",
        "TZ",
        "UTC",
        "--chdir",
        "/work",
        sandbox_node,
        script_in_sandbox,
        *worker_args,
    ]
    return (
        args,
        {"project_dir": "/project", "runtime_dir": runtime_mapped, "work_dir": "/work", "output_dir": "/work/out"},
        _clean_env("/work/home", "/work/tmp", "/node/bin"),
        "bubblewrap",
    )


def _validate_worker_event(event: Any, *, ready_seen: bool) -> dict[str, Any]:
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise RemotionProtocolError("Worker event must be an object with a string type")
    kind = event["type"]
    if kind not in ("ready", "progress", "log", "composition", "result", "error"):
        raise RemotionProtocolError(f"Unknown worker event type: {kind}")
    _validate_json_tree(event, "event")
    if kind == "ready":
        if event.get("protocol") != WORKER_PROTOCOL:
            raise RemotionProtocolError(f"Worker protocol mismatch: {event.get('protocol')!r}")
        if event.get("remotion_version") != REMOTION_VERSION:
            raise RemotionProtocolError(
                f"Worker runtime version {event.get('remotion_version')!r} does not match {REMOTION_VERSION}"
            )
    elif kind != "ready" and not ready_seen:
        raise RemotionProtocolError("Worker emitted events before the ready handshake")
    if kind == "result" and not isinstance(event.get("ok"), bool):
        raise RemotionProtocolError("Worker result event requires a boolean ok field")
    if kind == "error":
        if not isinstance(event.get("code"), str) or not isinstance(event.get("message"), str):
            raise RemotionProtocolError("Worker error event requires code and message strings")
    return event


def _terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except OSError:
            pass


def _run_worker_process(
    command: list[str],
    *,
    workdir: Path,
    env: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
    cancelled: Callable[[], bool] | None,
    on_event: Callable[[dict[str, Any]], None] | None,
) -> tuple[list[dict[str, Any]], str]:
    stdout_queue: queue.Queue[str | None] = queue.Queue()
    stderr_chunks: list[str] = []
    stderr_lock = threading.Lock()
    process = subprocess.Popen(
        command,
        cwd=str(workdir),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    assert process.stdin and process.stdout and process.stderr

    def read_stdout() -> None:
        try:
            for line in process.stdout:
                stdout_queue.put(line)
        finally:
            stdout_queue.put(None)

    def read_stderr() -> None:
        for line in process.stderr:
            with stderr_lock:
                stderr_chunks.append(line)
                if len(stderr_chunks) > 400:
                    del stderr_chunks[:100]

    stdout_thread = threading.Thread(target=read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()
    try:
        try:
            process.stdin.write(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n")
            process.stdin.flush()
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        events: list[dict[str, Any]] = []
        ready_seen = False
        buffered: list[str] = []
        deadline = time.monotonic() + timeout
        stream_closed = False
        while not stream_closed:
            if cancelled is not None and cancelled():
                _terminate(process)
                raise InterruptedError("Remotion worker cancelled")
            if time.monotonic() > deadline:
                _terminate(process)
                raise RemotionTimeoutError(
                    f"Remotion worker timed out after {timeout}s", code="timeout"
                )
            try:
                line = stdout_queue.get(timeout=0.05)
            except queue.Empty:
                if process.poll() is not None:
                    try:
                        line = stdout_queue.get(timeout=1.0)
                    except queue.Empty:
                        break
                else:
                    continue
            if line is None:
                stream_closed = True
                break
            text = line.strip()
            if not text:
                continue
            try:
                event = json.loads(text, parse_constant=_reject_json_constant)
            except ValueError as exc:
                _terminate(process)
                raise RemotionProtocolError(f"Worker emitted invalid JSON: {exc}") from exc
            event = _validate_worker_event(event, ready_seen=ready_seen)
            if event["type"] == "ready":
                ready_seen = True
            events.append(event)
            if on_event is not None:
                on_event(event)
        if buffered:
            text = "".join(buffered).strip()
            if text:
                try:
                    event = json.loads(text, parse_constant=_reject_json_constant)
                except ValueError as exc:
                    _terminate(process)
                    raise RemotionProtocolError(f"Worker emitted invalid JSON: {exc}") from exc
                event = _validate_worker_event(event, ready_seen=ready_seen)
                if event["type"] == "ready":
                    ready_seen = True
                events.append(event)
                if on_event is not None:
                    on_event(event)
        try:
            process.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _terminate(process)
            raise RemotionTimeoutError(f"Remotion worker timed out after {timeout}s", code="timeout") from None
        stdout_thread.join(timeout=1.0)
        stderr_thread.join(timeout=1.0)
        with stderr_lock:
            stderr = "".join(stderr_chunks)
        if process.returncode != 0:
            terminal = [event for event in events if event["type"] in ("error", "result")]
            if terminal:
                last = terminal[-1]
                if last["type"] == "error":
                    raise RemotionWorkerError(
                        f"{last.get('code')}: {last.get('message')}",
                        code=str(last.get("code")),
                        retryable=bool(last.get("retryable", False)),
                        events=events,
                        stderr=stderr[-4000:],
                    )
                if last["type"] == "result" and not last.get("ok"):
                    raise RemotionWorkerError(
                        f"{last.get('code', 'worker_error')}: {last.get('message', 'worker result failed')}",
                        code=str(last.get("code", "worker_error")),
                        retryable=bool(last.get("retryable", False)),
                        events=events,
                        stderr=stderr[-4000:],
                    )
            raise RemotionWorkerError(
                f"Remotion worker exited with status {process.returncode}",
                code="worker_exit",
                retryable=True,
                events=events,
                stderr=stderr[-4000:],
            )
        return events, stderr
    finally:
        _terminate(process)
        try:
            process.wait(timeout=1.0)
        except Exception:
            pass


def run_worker_request(
    directory: Path | str,
    request: dict[str, Any],
    *,
    runtime_dir: Path | str | None = None,
    node: Path | str | None = None,
    browser: Path | str | None = None,
    worker_script: Path | str | None = None,
    worker_args: tuple[str, ...] = (),
    trusted_fingerprint: str | None = None,
    trust_store: bool = True,
    timeout: float = 120.0,
    cancelled: Callable[[], bool] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    keep_workdir: bool = False,
    isolation: str = "strict",
) -> dict[str, Any]:
    """Execute one explicit protocol request inside the fail-closed sandbox."""
    root = Path(directory).resolve(strict=True)
    entry = request.get("entry", "index.tsx") if isinstance(request, dict) else "index.tsx"
    if not isinstance(entry, str) or not entry:
        raise RemotionProtocolError("Worker request needs a relative entry")
    fingerprint = require_trust(
        root,
        entry=entry,
        trusted_fingerprint=trusted_fingerprint,
        trust_store=trust_store,
    )
    validate_worker_request(request)
    if isolation not in ISOLATION_MODES:
        raise RemotionError(
            f"Unknown isolation mode {isolation!r}; expected one of {', '.join(ISOLATION_MODES)}"
        )
    if timeout <= 0 or not math.isfinite(timeout):
        raise RemotionError("Worker timeout must be positive and finite")
    diagnostics = runtime_diagnostics(
        root, entry=entry, runtime_dir=runtime_dir, browser=browser, node=node
    )
    if not diagnostics["ready"]:
        raise RemotionRuntimeError(
            "Pinned Remotion runtime is not ready: " + "; ".join(diagnostics["blockers"]),
            diagnostics=diagnostics,
        )
    runtime_root = Path(diagnostics["runtime"]["dir"])
    node_path = Path(str(diagnostics["node"]["path"])).resolve()
    script_source = Path(worker_script).resolve() if worker_script is not None else BUILTIN_WORKER
    if not script_source.is_file():
        raise RemotionError(f"Worker script does not exist: {script_source}")
    sandbox = sandbox_diagnostics(required=isolation)
    if sandbox["selected"] is None:
        raise RemotionIsolationError(
            "; ".join(sandbox["blockers"]) + "; refusing to run worker",
            diagnostics=sandbox,
        )
    backend = sandbox["selected"]
    work_parent = None
    workdir = Path(tempfile.mkdtemp(prefix="osc-remotion-work-", dir=work_parent))
    try:
        (workdir / "home").mkdir()
        (workdir / "tmp").mkdir()
        (workdir / "out").mkdir()
        (workdir / "worker").mkdir()
        script_copy = workdir / "worker" / "worker.mjs"
        shutil.copyfile(script_source, script_copy)
        if backend == "bubblewrap":
            command, mapping, env, backend = _build_bwrap(
                node_path,
                root,
                runtime_root,
                workdir,
                "/work/worker/worker.mjs",
                worker_args,
            )
            policy = {
                "network": "deny",
                "project_filesystem": "read-only",
                "runtime_filesystem": "read-only",
                "work_filesystem": "read-write",
                "secrets": "scrubbed",
                "sandbox": backend,
            }
        else:
            unshare = shutil.which("unshare")
            if not unshare:
                raise RemotionIsolationError(
                    "unshare executable disappeared before worker launch",
                    diagnostics=sandbox,
                )
            command = [
                unshare,
                "-rn",
                "--",
                str(node_path),
                str(script_copy),
                *worker_args,
            ]
            mapping = {
                "project_dir": str(root),
                "runtime_dir": str(runtime_root),
                "work_dir": str(workdir),
                "output_dir": str(workdir / "out"),
            }
            env = _clean_env(str(workdir / "home"), str(workdir / "tmp"), str(node_path.parent))
            backend = "unshare-net"
            policy = {
                "network": "deny",
                "project_filesystem": "host-visible",
                "runtime_filesystem": "host-visible",
                "work_filesystem": "read-write",
                "secrets": "scrubbed",
                "sandbox": backend,
            }
        payload = dict(request)
        payload["protocol"] = WORKER_PROTOCOL
        payload["expected_version"] = REMOTION_VERSION
        payload["project_dir"] = mapping["project_dir"]
        payload["runtime_dir"] = mapping["runtime_dir"]
        payload["work_dir"] = mapping["work_dir"]
        payload["output_dir"] = mapping["output_dir"]
        payload["entry"] = entry
        payload["policy"] = policy
        payload.setdefault("props", {})
        payload.setdefault("idempotency_key", uuid.uuid4().hex)
        events, stderr = _run_worker_process(
            command,
            workdir=workdir,
            env=env,
            payload=payload,
            timeout=timeout,
            cancelled=cancelled,
            on_event=on_event,
        )
        ready = next((event for event in events if event["type"] == "ready"), None)
        if ready is None:
            raise RemotionProtocolError("Worker exited without a ready handshake")
        errors = [event for event in events if event["type"] == "error"]
        results = [event for event in events if event["type"] == "result"]
        if errors:
            error = errors[-1]
            raise RemotionWorkerError(
                f"{error.get('code')}: {error.get('message')}",
                code=str(error.get("code")),
                retryable=bool(error.get("retryable", False)),
                events=events,
                stderr=stderr[-4000:],
            )
        if not results:
            raise RemotionProtocolError("Worker exited without a result event")
        result = results[-1]
        if not result.get("ok"):
            raise RemotionWorkerError(
                f"{result.get('code', 'worker_error')}: {result.get('message', 'worker failed')}",
                code=str(result.get("code", "worker_error")),
                retryable=bool(result.get("retryable", False)),
                events=events,
                stderr=stderr[-4000:],
            )
        report = {
            "protocol": WORKER_PROTOCOL,
            "kind": request["kind"],
            "runtime_version": ready.get("remotion_version"),
            "sandbox": backend,
            "isolation": {
                "required": isolation,
                "backend": backend,
                "level": sandbox["level"],
                "strict": sandbox["level"] == "strict",
                "network": policy["network"],
                "filesystem": policy["project_filesystem"],
            },
            "isolation_diagnostics": sandbox,
            "result": result,
            "events": events,
            "source_fingerprint": fingerprint,
            "diagnostics": diagnostics,
            "stderr": stderr[-4000:],
        }
        if keep_workdir:
            report["workdir"] = workdir
        else:
            shutil.rmtree(workdir, ignore_errors=True)
        return report
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


# High-level requests keep the temporary workdir alive until the caller copies
# outputs, so they use a context-style cleanup helper.
def _cleanup_workdir(report: dict[str, Any]) -> None:
    workdir = report.pop("workdir", None)
    if workdir:
        shutil.rmtree(workdir, ignore_errors=True)


def _normalize_composition(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise RemotionProtocolError("Worker composition entry must be an object")
    identifier = record.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise RemotionProtocolError("Worker composition requires an id")
    normalized = dict(record)
    normalized.setdefault("id", identifier)
    normalized.setdefault("width", None)
    normalized.setdefault("height", None)
    normalized.setdefault("fps", None)
    normalized.setdefault("durationInFrames", None)
    if "duration_in_frames" not in normalized and normalized.get("durationInFrames") is not None:
        normalized["duration_in_frames"] = normalized["durationInFrames"]
    normalized.setdefault("props", {})
    normalized.setdefault("folder", "")
    normalized.setdefault("version", REMOTION_VERSION)
    if normalized.get("version") != REMOTION_VERSION:
        raise RemotionProtocolError(
            f"Composition {identifier} version does not match pinned {REMOTION_VERSION}"
        )
    return normalized


def discover_compositions(
    directory: Path | str,
    *,
    entry: str = "index.tsx",
    runtime_dir: Path | str | None = None,
    node: Path | str | None = None,
    browser: Path | str | None = None,
    worker_script: Path | str | None = None,
    trusted_fingerprint: str | None = None,
    trust_store: bool = True,
    timeout: float = 120.0,
    cancelled: Callable[[], bool] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Discover compositions through the trusted, sandboxed pinned worker."""
    request = {"kind": "discover", "entry": entry}
    report = run_worker_request(
        directory,
        request,
        runtime_dir=runtime_dir,
        node=node,
        browser=browser,
        worker_script=worker_script,
        trusted_fingerprint=trusted_fingerprint,
        trust_store=trust_store,
        timeout=timeout,
        cancelled=cancelled,
        on_event=on_event,
    )
    try:
        result = report["result"]
        compositions = result.get("compositions")
        if not isinstance(compositions, list):
            raise RemotionProtocolError("Discover result requires a compositions list")
        normalized = [_normalize_composition(item) for item in compositions]
        ids = [item["id"] for item in normalized]
        if len(set(ids)) != len(ids):
            raise RemotionProtocolError("Discover result contains duplicate composition ids")
        return {
            "compositions": normalized,
            "count": len(normalized),
            "runtime_version": report["runtime_version"],
            "pinned_version": REMOTION_VERSION,
            "sandbox": report["sandbox"],
            "source_fingerprint": report["source_fingerprint"],
            "protocol": WORKER_PROTOCOL,
            "events": report["events"],
            "diagnostics": report["diagnostics"],
        }
    finally:
        _cleanup_workdir(report)


def render_composition(
    directory: Path | str,
    composition: str,
    output: Path | str,
    *,
    entry: str = "index.tsx",
    props: dict[str, Any] | None = None,
    runtime_dir: Path | str | None = None,
    node: Path | str | None = None,
    browser: Path | str | None = None,
    worker_script: Path | str | None = None,
    trusted_fingerprint: str | None = None,
    trust_store: bool = True,
    timeout: float = 600.0,
    cancelled: Callable[[], bool] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    codec: str = "prores4444",
    pixel_format: str = "yuva444p10le",
    transparent: bool = True,
    muted: bool = False,
    frame_range: tuple[int, int] | list[int] | None = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Render through the trusted pinned worker and install the output atomically."""
    target = Path(output).resolve()
    if target.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {target}")
    if not target.parent.is_dir():
        raise RemotionError(f"Output directory does not exist: {target.parent}")
    if not isinstance(composition, str) or not composition:
        raise RemotionError("Composition id must be a nonempty string")
    suffix = target.suffix or ".mkv"
    output_name = f"render{suffix}"
    request: dict[str, Any] = {
        "kind": "render",
        "entry": entry,
        "composition": composition,
        "props": dict(props or {}),
        "output_name": output_name,
        "codec": codec,
        "pixel_format": pixel_format,
        "transparent": bool(transparent),
        "muted": bool(muted),
    }
    if frame_range is not None:
        request["frame_range"] = list(frame_range)
    idempotency = hashlib.sha256(
        json.dumps(
            {key: request[key] for key in sorted(request) if key != "entry"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        + composition.encode()
    ).hexdigest()
    request["idempotency_key"] = idempotency
    report = run_worker_request(
        directory,
        request,
        runtime_dir=runtime_dir,
        node=node,
        browser=browser,
        worker_script=worker_script,
        worker_args=(),
        trusted_fingerprint=trusted_fingerprint,
        trust_store=trust_store,
        timeout=timeout,
        cancelled=cancelled,
        on_event=on_event,
        keep_workdir=True,
    )
    try:
        workdir = Path(report["workdir"])
        result = report["result"]
        relative = result.get("output")
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            raise RemotionProtocolError("Render result requires a relative output path")
        candidate = (workdir / "out" / relative).resolve()
        if not candidate.is_relative_to((workdir / "out").resolve()):
            raise RemotionProtocolError("Render output escapes the sandboxed output directory")
        if not candidate.is_file():
            raise RemotionProtocolError(f"Worker did not write declared output: {relative}")
        temporary = target.parent / f".tmp-{uuid.uuid4().hex}.{suffix.lstrip('.') or 'bin'}"
        shutil.copyfile(candidate, temporary)
        os.replace(temporary, target)
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return {
            "output": str(target),
            "bytes": target.stat().st_size,
            "sha256": digest.hexdigest(),
            "composition": composition,
            "runtime_version": report["runtime_version"],
            "pinned_version": REMOTION_VERSION,
            "sandbox": report["sandbox"],
            "source_fingerprint": report["source_fingerprint"],
            "protocol": WORKER_PROTOCOL,
            "events": report["events"],
            "result": {key: value for key, value in result.items() if key not in ("type", "ok")},
        }
    finally:
        _cleanup_workdir(report)
