"""Manifest validation, assembly, rebuild recipes, and writing."""

from __future__ import annotations

import math
import shlex
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..delivery import (
    json_text,
    safe_relative_path,
    sha256_bytes,
)
from ..effects import Grade, Picture
from ..model import Project
from ..sound import Mix
from ..timing import FrameRange
from ._constants import (
    _BUILT_IN_EFFECTS,
    _PATHLIKE_META,
    HANDOFF_FORMAT,
    NOTICE_FORMAT,
    POLICIES,
    REBUILD_FORMAT,
)
from ._deps import _plan_dependencies
from ._strict import (
    _is_absolute_like,
    _write_new_text,
    detect_tools,
    engine_info,
    validate_finite,
)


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
