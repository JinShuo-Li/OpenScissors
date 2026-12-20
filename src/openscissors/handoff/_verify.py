"""Checksum, manifest, notice, rebuild, preview, and bundle verification."""

from __future__ import annotations

import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..delivery import (
    _asset_resource_paths,
    extract_archive,
    resolve_within,
    safe_relative_path,
    sha256_bytes,
    sha256_file,
)
from ..model import Project
from ..store import Document
from ._constants import REBUILD_FORMAT, VERIFY_FORMAT
from ._manifest import _manifest_disclosures, _validate_manifest
from ._resolve import (
    _dependency_is_directory,
    _expected_dependency_digest,
    _resolution_expected_digest,
    _resolve_dependency_target,
    _target_exists,
    _verify_directory_dependency,
    _verify_file_dependency,
)
from ._strict import _read_json, loads_strict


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
