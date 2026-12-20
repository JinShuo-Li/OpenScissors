"""Offline preflight checks for handoff manifests and bundles."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..delivery import (
    _asset_resource_paths,
    resolve_within,
)
from ..model import Project
from ..store import Document
from ._constants import DEFAULT_TOOLS_REQUIRED, PREFLIGHT_FORMAT
from ._manifest import _manifest_disclosures, _validate_manifest
from ._resolve import (
    _dependency_is_directory,
    _evaluate_dependency_target,
    _expected_dependency_digest,
    _materialize_manifest_target,
    _normalize_resolve_map,
    _resolution_expected_digest,
    _resolve_dependency_target,
    _SearchIndex,
    _verify_directory_dependency,
    _verify_file_dependency,
)
from ._strict import _probe_tool, engine_info
from ._verify import (
    _check_bundle_files,
    _check_checksum_file,
    _check_notice,
    _check_preview,
    _check_project,
    _check_rebuild,
)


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
