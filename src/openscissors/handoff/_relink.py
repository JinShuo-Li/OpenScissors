"""Checksum-aware relinking, resealing, and bundle project editing."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..delivery import (
    SELECTION_FORMAT,
    _asset_resource_paths,
    _normalize_mappings,
    _safe_suffix,
    _update,
    _write_document,
    json_text,
    resolve_within,
    safe_relative_path,
    sha256_bytes,
    sha256_file,
)
from ..model import Project
from ..store import Document, Store
from ._bundle import (
    _apply_project_paths,
    _bundle_files_records,
    _finalize_bundle_files,
    _project_path_values,
)
from ._constants import HANDOFF_FORMAT, RELINK_FORMAT
from ._manifest import _assert_manifest_portable, _validate_manifest
from ._resolve import (
    _dependency_is_directory,
    _evaluate_dependency_target,
    _normalize_resolve_map,
    _owner_project_path,
    _resolution_expected_digest,
    _resolve_dependency_target,
    _SearchIndex,
    _target_exists,
)
from ._strict import _path_record, _scan_directory, _slug, loads_strict
from ._verify import _read_bundle_manifest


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
