"""Strict JSON loading, finite checks, portable paths, and tool detection."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path
from typing import Any

from ..delivery import (
    sha256_file,
)
from ._constants import (
    _DRIVE_RE,
    _HEAVY_DIRS,
    _SAFE_SLUG,
    DEFAULT_TOOLS_REQUIRED,
    TOOL_COMMANDS,
)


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
