"""Deterministic handoff bundle and archive creation."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..delivery import (
    _archive_format_for,
    _copy_file,
    _rewrite_project_resources,
    _safe_suffix,
    _selection_payload,
    _update,
    _write_document,
    json_text,
    resolve_within,
    sha256_bytes,
    sha256_file,
    write_archive,
)
from ..model import Project
from ..store import Document
from ..timing import FrameRange
from ._constants import HANDOFF_FORMAT, REBUILD_FORMAT
from ._deps import _plan_dependencies
from ._licenses import notice_text
from ._manifest import (
    _assemble_manifest,
    _assert_manifest_portable,
    _coerce_window,
    _default_preview_window,
    _preview_permission,
    _preview_report,
    _rebuild_recipe,
    _rebuild_script,
    _validate_manifest,
    _validate_window,
)
from ._strict import (
    _is_absolute_like,
    _path_record,
    _scan_directory,
    _slug,
    detect_tools,
    engine_info,
)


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
                from ..media import render as render_media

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
