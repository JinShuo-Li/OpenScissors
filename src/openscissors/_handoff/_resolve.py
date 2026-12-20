"""Dependency digest verification and offline target resolution."""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..delivery import (
    _relink_path_value,
    extract_archive,
    resolve_within,
    sha256_file,
)
from ..model import Project
from ._constants import _HEAVY_DIRS
from ._strict import _digest_directory_files, _is_absolute_like, _read_json, _safe_basename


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
