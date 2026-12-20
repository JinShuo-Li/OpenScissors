"""Cache inventory, active-job protection and explicit garbage collection."""

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

CACHE_DIRECTORIES = (
    "frames",
    "nested",
    "proxies",
    "analysis",
    "search",
    "segments",
    "mixes",
)
DURABLE_DIRECTORIES = ("motion-media",)


def _alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    error_access_denied = 5
    still_active = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return ctypes.get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _active_directory(root: Path) -> Path:
    return root / ".osc" / "active"


def _read_active(root: Path) -> list[dict]:
    directory = _active_directory(root)
    live = []
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            try:
                entry = json.loads(path.read_text(encoding="utf8"))
                if _alive(int(entry.get("pid", 0))):
                    live.append(entry)
                    continue
            except (OSError, ValueError, TypeError):
                pass
            # Stale markers from crashed processes are cleaned opportunistically.
            path.unlink(missing_ok=True)
    return live


@contextmanager
def active_job(root: Path, kind: str):
    """Mark this process as using the project cache while a job is running."""
    directory = _active_directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{os.getpid()}-{uuid4().hex}.json"
    payload = {"pid": os.getpid(), "kind": kind, "started": time.time()}
    path.write_text(json.dumps(payload), encoding="utf8")
    try:
        yield payload
    finally:
        path.unlink(missing_ok=True)


def _directory_inventory(directory: Path) -> dict:
    files = []
    total = 0
    if directory.is_dir():
        for path in sorted(directory.rglob("*")):
            if path.is_file() and not path.is_symlink():
                size = path.stat().st_size
                files.append((path, size))
                total += size
    return {"files": len(files), "bytes": total, "path": directory, "entries": files}


def _resolve_references(documents, root: Path) -> set[Path]:
    referenced: set[Path] = set()
    for project in documents:
        for asset in project.assets:
            if not asset.path:
                continue
            path = Path(asset.path)
            if not path.is_absolute():
                path = root / path
            referenced.add(path.resolve())
    return referenced


def inventory(project, root: Path) -> dict:
    """Report cache and durable-media sizes without changing anything."""
    root = Path(root)
    cache = {}
    for name in CACHE_DIRECTORIES:
        stats = _directory_inventory(root / ".osc" / name)
        cache[name] = {
            "files": stats["files"],
            "bytes": stats["bytes"],
            "path": str((root / ".osc" / name).relative_to(root)),
        }
    durable = {}
    for name in DURABLE_DIRECTORIES:
        stats = _directory_inventory(root / name)
        durable[name] = {
            "files": stats["files"],
            "bytes": stats["bytes"],
            "path": name,
        }
    return {
        "revision": getattr(project, "revision", None),
        "cache": cache,
        "durable": durable,
        "cache_bytes": sum(item["bytes"] for item in cache.values()),
        "durable_bytes": sum(item["bytes"] for item in durable.values()),
    }


def gc(
    store,
    *,
    dry_run: bool = False,
    durable: bool = False,
) -> dict:
    """Evict regenerable caches; optionally prune unreferenced durable media.

    Durable `motion-media` files stay unless `durable` is explicitly requested,
    and files referenced by the current project or any retained undo/redo
    snapshot are always protected. Active jobs block destructive runs.
    """
    root = store.path.parent
    document = store.document()
    snapshots = (document.current, *document.undo, *document.redo)
    live = _read_active(root)
    if live and not dry_run:
        kinds = sorted({entry.get("kind", "job") for entry in live})
        raise ValueError(
            "Active jobs are using the project cache: "
            + ", ".join(kinds)
            + ". Wait for them to finish or rerun with --dry-run"
        )

    cache_report = {}
    for name in CACHE_DIRECTORIES:
        directory = root / ".osc" / name
        stats = _directory_inventory(directory)
        candidates = [(path, size) for path, size in stats["entries"]]
        cache_report[name] = {
            "files": stats["files"],
            "bytes": stats["bytes"],
            "candidates": len(candidates),
            "candidate_bytes": sum(size for _, size in candidates),
            "deleted_files": 0,
            "deleted_bytes": 0,
            "path": str((root / ".osc" / name).relative_to(root)),
        }
        if not dry_run:
            for path, size in candidates:
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                cache_report[name]["deleted_files"] += 1
                cache_report[name]["deleted_bytes"] += size

    referenced = _resolve_references(snapshots, root)
    durable_report = {}
    for name in DURABLE_DIRECTORIES:
        directory = root / name
        stats = _directory_inventory(directory)
        protected = 0
        protected_bytes = 0
        removable = []
        for path, size in stats["entries"]:
            resolved = path.resolve()
            if resolved in referenced or path in referenced:
                protected += 1
                protected_bytes += size
            else:
                removable.append((path, size))
        entry = {
            "files": stats["files"],
            "bytes": stats["bytes"],
            "referenced_files": protected,
            "referenced_bytes": protected_bytes,
            "unreferenced_files": len(removable),
            "unreferenced_bytes": sum(size for _, size in removable),
            "deleted_files": 0,
            "deleted_bytes": 0,
            "path": name,
        }
        if durable and not dry_run:
            for path, size in removable:
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                entry["deleted_files"] += 1
                entry["deleted_bytes"] += size
            for directory_path in sorted(directory.rglob("*"), reverse=True):
                if directory_path.is_dir():
                    try:
                        directory_path.rmdir()
                    except OSError:
                        pass
        durable_report[name] = entry

    return {
        "revision": document.current.revision,
        "dry_run": dry_run,
        "durable_requested": durable,
        "active_jobs": live,
        "cache": cache_report,
        "durable": durable_report,
        "freed_bytes": sum(item["deleted_bytes"] for item in cache_report.values())
        + sum(item["deleted_bytes"] for item in durable_report.values()),
    }
