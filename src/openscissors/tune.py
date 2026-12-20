"""Development tuning workbench for reproducible component experiments.

Cases snapshot a project and request, sweeps produce isolated candidate edits and
preview windows, comparisons reuse the synchronized A/B viewer, decisions are
recorded with correction cost, and reports aggregate evidence for promotion.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import ImageFont

from .captions import Style
from .compare import compare, resolve_variant
from .components import (
    ComponentEdit,
    ComponentSelection,
    Registry,
    inspect_package,
    plan_component,
)
from .inspection import inspect
from .manifest import source_manifest, write_project
from .media import render
from .model import Project
from .store import Store
from .timing import FrameRange

CASE_FORMAT = "openscissors.tune.case/1"
SWEEP_FORMAT = "openscissors.tune.sweep/1"
COMPARE_FORMAT = "openscissors.tune.compare/1"
DECISION_FORMAT = "openscissors.tune.decision/1"
REPORT_FORMAT = "openscissors.tune.report/1"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(.*)$")
_PRESET_LINE = re.compile(r"(?m)^presets\s*=\s*\[[^\]]*\]\s*$")
_VERSION_LINE = re.compile(r"(?m)^version\s*=\s*\"[^\"]*\"\s*$")


def _json_value(value: Any, label: str) -> Any:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be finite JSON: {exc}") from exc
    return json.loads(encoded)


def _safe_name(name: str, label: str) -> str:
    if not isinstance(name, str) or not _SAFE_NAME.match(name) or name in (".", ".."):
        raise ValueError(f"{label} must match {_SAFE_NAME.pattern}")
    return name


def _case_dir(cases_dir: Path | str | None, store: Store | None = None) -> Path:
    if cases_dir is not None:
        return Path(cases_dir).resolve()
    if store is None:
        raise ValueError("Provide cases_dir or a project store")
    return (store.path.parent / ".osc" / "tune" / "cases").resolve()


def _load_json(path: Path, label: str) -> dict:
    if not path.is_file():
        raise FileNotFoundError(path)
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")
    return data


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _json_value(data, str(path))
    with path.open("w", encoding="utf8") as handle:
        handle.write(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def _atomic_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _json_value(data, str(path))
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf8", dir=path.parent, delete=False
    ) as handle:
        handle.write(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _request_payload(
    request: dict,
    *,
    params: dict | None = None,
) -> dict:
    payload: dict[str, Any] = {
        "op": "component",
        "action": request.get("action", "apply"),
        "component": request["component"],
        "selection": request.get("selection") or {},
        "params": request.get("params", {}) if params is None else params,
        "tokens": request.get("tokens") or {},
        "inputs": request.get("inputs") or {},
        "speech_seconds": request.get("speech_seconds") or [],
    }
    if request.get("preset") is not None:
        payload["preset"] = request["preset"]
    if request.get("instance") is not None:
        payload["instance"] = request["instance"]
    return payload


def _edit_from_request(request: dict, *, params: dict | None = None) -> ComponentEdit:
    return ComponentEdit.model_validate(_request_payload(request, params=params))


def _case_path(cases_dir: Path, case_id: str) -> Path:
    _safe_name(case_id, "case ID")
    return cases_dir / case_id


def _load_case(cases_dir: Path | str, case_id: str) -> tuple[Path, dict]:
    cases = Path(cases_dir).resolve()
    directory = _case_path(cases, case_id)
    case = _load_json(directory / "case.json", f"case {case_id}")
    if case.get("format") != CASE_FORMAT:
        raise ValueError(f"Unsupported case format for {case_id}")
    if case.get("id") != case_id:
        raise ValueError(f"Case ID mismatch for {case_id}")
    return directory, case


def _project_path(directory: Path, relative: str) -> Path:
    candidate = (directory / relative).resolve()
    if not candidate.is_relative_to(directory.resolve()):
        raise ValueError(f"Project file escapes its directory: {relative}")
    if not candidate.is_file():
        raise FileNotFoundError(candidate)
    return candidate


def _load_project_file(path: Path) -> Project:
    return Store(path).load()


def _case_request(case: dict) -> dict:
    request = case.get("request")
    if not isinstance(request, dict):
        raise ValueError("Case manifest is missing request")
    return request


def create_case(
    store: Store,
    case_id: str,
    component: str,
    *,
    preset: str | None = None,
    instance: str | None = None,
    selection: dict | None = None,
    params: dict | None = None,
    tokens: dict | None = None,
    inputs: dict | None = None,
    speech_seconds: list | tuple = (),
    intent: str = "",
    material: str | None = None,
    source_session: str | None = None,
    speaker: str | None = None,
    editor: str | None = None,
    protected: list[str] | tuple[str, ...] = (),
    reference: str | None = None,
    manual: str | None = None,
    cases_dir: Path | str | None = None,
    action: str = "apply",
) -> dict:
    """Snapshot a project, request, fingerprints, reference and intent as a case."""
    _safe_name(case_id, "case ID")
    cases = _case_dir(cases_dir, store)
    destination = _case_path(cases, case_id)
    if destination.exists():
        raise FileExistsError(f"Case already exists: {destination}")
    project = store.load()
    root = store.path.parent.resolve()
    selection_data = _json_value(selection or {}, "selection")
    ComponentSelection.model_validate(selection_data)
    params_data = _json_value(params or {}, "params")
    tokens_data = _json_value(tokens or {}, "tokens")
    inputs_data = _json_value(inputs or {}, "inputs")
    speech_data = _json_value(list(speech_seconds), "speech_seconds")
    request = {
        "component": component,
        "action": action,
        "preset": preset,
        "instance": instance,
        "selection": ComponentSelection.model_validate(selection_data).model_dump(mode="json"),
        "params": params_data,
        "tokens": tokens_data,
        "inputs": inputs_data,
        "speech_seconds": speech_data,
    }
    edit = _edit_from_request(request)
    registry = Registry(root)
    registry.entry(component)
    if preset is not None and preset not in registry.manifest(component).presets:
        raise ValueError(f"Unknown preset {preset} for component {component}")
    protected_list = []
    for item in protected:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("Protected objects must be non-empty path or ID strings")
        if item not in protected_list:
            protected_list.append(item)

    reference_info: dict[str, Any]
    manual_info: dict[str, Any] | None = None
    reference_project: Project | None = None
    manual_project: Project | None = None
    if reference is not None:
        reference_project, reference_name = resolve_variant(store, reference)
        reference_info = {
            "spec": reference,
            "name": reference_name,
            "file": "reference.osc.json",
            "revision": reference_project.revision,
        }
    else:
        reference_info = {
            "spec": "snapshot",
            "name": "snapshot",
            "file": "snapshot.osc.json",
            "revision": project.revision,
        }
    if manual is not None:
        manual_project, manual_name = resolve_variant(store, manual)
        manual_info = {
            "spec": manual,
            "name": manual_name,
            "file": "manual.osc.json",
            "revision": manual_project.revision,
        }

    seq = project.sequence(edit.selection.sequence)
    manifest = source_manifest(
        project,
        root,
        sequence=seq.id,
        selection=edit.selection.range,
        name=case_id,
    )
    fingerprints = {
        entry["id"]: entry["fingerprint"] for entry in manifest["assets"]
    }
    window = (
        edit.selection.range.model_dump(mode="json")
        if edit.selection.range is not None
        else None
    )
    case = {
        "format": CASE_FORMAT,
        "id": case_id,
        "project_root": str(root),
        "project_file": "snapshot.osc.json",
        "request": request,
        "intent": str(intent or ""),
        "material": material,
        "source_session": source_session,
        "speaker": speaker,
        "editor": editor,
        "protected": protected_list,
        "selection_window": window,
        "reference": reference_info,
        "manual": manual_info,
        "source_fingerprints": fingerprints,
        "source_manifest": manifest,
        "snapshot_revision": project.revision,
    }
    cases.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=cases, prefix=f".{case_id}-"))
    try:
        write_project(project, temporary / "snapshot.osc.json")
        if reference_project is not None:
            write_project(reference_project, temporary / "reference.osc.json")
        if manual_project is not None:
            write_project(manual_project, temporary / "manual.osc.json")
        _write_json(temporary / "case.json", case)
        os.rename(temporary, destination)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return case


def _case_root(case_dir: Path, case: dict) -> Path:
    root = Path(case["project_root"]).resolve()
    if not root.is_dir():
        raise ValueError(f"Case project root no longer exists: {root}")
    return root


def _grid_settings(grid: dict | None) -> list[dict]:
    if grid is None:
        return []
    if not isinstance(grid, dict):
        raise ValueError("grid must be a JSON object mapping parameter names to value lists")
    settings: list[dict] = []
    keys = sorted(grid)
    axes = []
    for key in keys:
        if not isinstance(key, str) or not key:
            raise ValueError("Grid parameter names must be non-empty strings")
        values = grid[key]
        if not isinstance(values, list) or not values:
            raise ValueError(f"Grid parameter {key} must map to a non-empty list")
        axes.append(_json_value(values, f"grid.{key}"))
    if not keys:
        return []
    for combination in itertools.product(*axes):
        settings.append(dict(zip(keys, combination, strict=True)))
    return settings


def _merge_params(base: dict, override: dict) -> dict:
    merged = dict(base)
    merged.update(override)
    return _json_value(merged, "parameters")


def _expand_affected(
    affected: list[dict],
    fallback: FrameRange | None,
    *,
    fps: Fraction,
    context_seconds: float,
    duration: int,
) -> FrameRange:
    if not math.isfinite(context_seconds) or context_seconds < 0:
        raise ValueError("context_seconds must be a finite non-negative number")
    spans = [
        FrameRange.model_validate(item)
        for item in affected
        if isinstance(item, dict) and "start" in item and "end" in item
    ]
    if not spans and fallback is not None:
        spans = [fallback]
    if not spans:
        return FrameRange(start=0, end=duration)
    context_frames = int(round(context_seconds * float(fps)))
    start = max(0, min(span.start for span in spans) - context_frames)
    end = min(duration, max(span.end for span in spans) + context_frames)
    if end <= start:
        raise ValueError("Affected spans do not produce a renderable window")
    return FrameRange(start=start, end=end)


def _variant_dir(sweep_dir: Path, name: str) -> Path:
    return sweep_dir / "variants" / f"{name}.osc.json"


def _preview_path(sweep_dir: Path, name: str) -> Path:
    return sweep_dir / "previews" / f"{name}.mp4"


def _sweep_dir(case_dir: Path, sweep_id: str) -> Path:
    _safe_name(sweep_id, "sweep ID")
    return case_dir / "sweeps" / sweep_id


def load_sweep(case_dir: Path, sweep_id: str) -> tuple[Path, dict]:
    directory = _sweep_dir(case_dir, sweep_id)
    sweep = _load_json(directory / "sweep.json", f"sweep {sweep_id}")
    if sweep.get("format") != SWEEP_FORMAT:
        raise ValueError(f"Unsupported sweep format for {sweep_id}")
    if sweep.get("case_id") != case_dir.name:
        raise ValueError(f"Sweep {sweep_id} belongs to a different case")
    return directory, sweep


def sweep_case(
    cases_dir: Path | str,
    case_id: str,
    sweep_id: str,
    *,
    grid: dict | None = None,
    settings: list[dict] | None = None,
    context_seconds: float = 2.0,
    render_previews: bool = True,
) -> dict:
    """Generate isolated candidate edits and render the changed window plus context."""
    _safe_name(sweep_id, "sweep ID")
    cases = Path(cases_dir).resolve()
    case_dir, case = _load_case(cases, case_id)
    sweep_dir = _sweep_dir(case_dir, sweep_id)
    if sweep_dir.exists():
        raise FileExistsError(f"Sweep already exists: {sweep_dir}")
    root = _case_root(case_dir, case)
    project = _load_project_file(_project_path(case_dir, case["project_file"]))
    request = _case_request(case)
    base_params = dict(request.get("params") or {})
    overrides = _grid_settings(grid)
    if settings is not None:
        if not isinstance(settings, list):
            raise ValueError("settings must be a list of parameter objects")
        for index, item in enumerate(settings):
            if not isinstance(item, dict):
                raise ValueError(f"settings[{index}] must be a JSON object")
            overrides.append(_json_value(item, f"settings[{index}]"))
    if grid is not None and settings is not None:
        raise ValueError("Provide either grid or settings, not both")
    seq_id = (request.get("selection") or {}).get("sequence") or "main"
    seq = project.sequence(seq_id)
    registry = Registry(root)

    planned: list[dict[str, Any]] = []
    seen_resolved: dict[str, str] = {}
    deduplicated: list[dict[str, Any]] = []

    def plan_candidate(
        name: str,
        override: dict,
        *,
        is_default: bool,
        source: str,
    ) -> dict[str, Any]:
        params = _merge_params(base_params, override)
        edit = _edit_from_request(request, params=params)
        result = plan_component(project, root, edit, registry)
        resolved = _json_value(result.report["params"], f"{name} resolved params")
        key = json.dumps(resolved, sort_keys=True, ensure_ascii=False, allow_nan=False)
        same_as = seen_resolved.get(key)
        if same_as is not None:
            deduplicated.append(
                {
                    "name": name,
                    "source": source,
                    "params": params,
                    "resolved_params": resolved,
                    "same_as": same_as,
                }
            )
            return {}
        seen_resolved[key] = name
        return {
            "name": name,
            "kind": "candidate",
            "is_default": is_default,
            "source": source,
            "request_params": params,
            "params": resolved,
            "project": result.project,
            "metadata": _json_value(result.report.get("metadata") or {}, "metadata"),
            "affected": _json_value(result.report.get("affected") or [], "affected"),
            "operations": len(result.report.get("operations") or []),
            "tasks": len(result.report.get("tasks") or []),
            "hints": len(result.report.get("hints") or []),
        }

    default = plan_candidate("default", {}, is_default=True, source="request")
    if not default:
        raise ValueError("Default candidate did not produce a unique plan")
    planned.append(default)
    for index, override in enumerate(overrides, 1):
        candidate = plan_candidate(
            f"candidate-{index:02d}",
            _json_value(override, f"settings[{index}]"),
            is_default=False,
            source="grid",
        )
        if candidate:
            final_name = f"candidate-{len(planned):02d}"
            key = json.dumps(
                candidate["params"], sort_keys=True, ensure_ascii=False, allow_nan=False
            )
            candidate["name"] = final_name
            seen_resolved[key] = final_name
            planned.append(candidate)

    reference_file = case["reference"]["file"]
    reference_project = _load_project_file(_project_path(case_dir, reference_file))
    planned.append(
        {
            "name": "reference",
            "kind": "reference",
            "is_default": False,
            "source": case["reference"].get("spec", "snapshot"),
            "request_params": None,
            "params": None,
            "project": reference_project,
            "metadata": {},
            "affected": [],
            "operations": 0,
            "tasks": 0,
            "hints": 0,
        }
    )
    if case.get("manual"):
        manual_project = _load_project_file(
            _project_path(case_dir, case["manual"]["file"])
        )
        planned.append(
            {
                "name": "manual",
                "kind": "manual",
                "is_default": False,
                "source": case["manual"].get("spec", "manual"),
                "request_params": None,
                "params": None,
                "project": manual_project,
                "metadata": {},
                "affected": [],
                "operations": 0,
                "tasks": 0,
                "hints": 0,
            }
        )

    all_affected = [span for item in planned for span in item["affected"]]
    selection_window = (
        FrameRange.model_validate(case["selection_window"])
        if case.get("selection_window")
        else None
    )
    viewport = _expand_affected(
        all_affected,
        selection_window,
        fps=seq.fps,
        context_seconds=context_seconds,
        duration=seq.duration_frames,
    )
    context_frames = int(round(context_seconds * float(seq.fps)))
    case_dir.mkdir(parents=True, exist_ok=True)
    sweeps_root = case_dir / "sweeps"
    sweeps_root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=sweeps_root, prefix=f".{sweep_id}-"))
    variants_manifest: list[dict[str, Any]] = []
    total_ms = 0.0
    try:
        for item in planned:
            project_file = _variant_dir(temporary, item["name"])
            project_file.parent.mkdir(parents=True, exist_ok=True)
            write_project(item["project"], project_file)
            entry = {
                "name": item["name"],
                "kind": item["kind"],
                "is_default": item["is_default"],
                "source": item["source"],
                "request_params": item["request_params"],
                "params": item["params"],
                "project_file": project_file.relative_to(temporary).as_posix(),
                "metadata": item["metadata"],
                "affected": item["affected"],
                "operation_count": item["operations"],
                "task_count": item["tasks"],
                "hint_count": item["hints"],
                "preview_file": None,
                "preview": None,
            }
            if render_previews:
                preview = _preview_path(temporary, item["name"])
                preview.parent.mkdir(parents=True, exist_ok=True)
                stats: dict[str, Any] = {}
                started = time.perf_counter()
                render(
                    item["project"],
                    seq_id,
                    preview,
                    root=root,
                    window=viewport,
                    preview=True,
                    stats=stats,
                )
                elapsed = (time.perf_counter() - started) * 1000.0
                total_ms += elapsed
                entry["preview_file"] = preview.relative_to(temporary).as_posix()
                entry["preview"] = {
                    "frames": viewport.length,
                    "render_ms": round(elapsed, 3),
                    "cache": _json_value(stats, "render stats"),
                }
            else:
                entry["preview_file"] = None
                entry["preview"] = {"frames": 0, "render_ms": 0.0, "cache": {}}
            variants_manifest.append(entry)
        sweep = {
            "format": SWEEP_FORMAT,
            "case_id": case_id,
            "id": sweep_id,
            "sequence": seq_id,
            "grid": _json_value(grid, "grid") if grid is not None else None,
            "settings": _json_value(settings, "settings") if settings is not None else None,
            "context_seconds": context_seconds,
            "context_frames": context_frames,
            "viewport": viewport.model_dump(mode="json"),
            "deduplicated": deduplicated,
            "variants": variants_manifest,
            "name_order": [item["name"] for item in variants_manifest],
            "rendered": bool(render_previews),
            "total_render_ms": round(total_ms, 3),
            "total_frames": viewport.length * len(variants_manifest)
            if render_previews
            else 0,
        }
        _write_json(temporary / "sweep.json", sweep)
        os.rename(temporary, sweep_dir)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return sweep


def _sweep_variant_info(case_dir: Path, sweep_id: str, name: str) -> dict:
    sweep_dir, sweep = load_sweep(case_dir, sweep_id)
    for variant in sweep["variants"]:
        if variant["name"] == name:
            project_path = _project_path(sweep_dir, variant["project_file"])
            preview_path = (
                _project_path(sweep_dir, variant["preview_file"])
                if variant.get("preview_file")
                else None
            )
            return {
                "name": name,
                "variant": variant,
                "project": _load_project_file(project_path),
                "project_file": project_path,
                "preview_file": preview_path,
                "viewport": FrameRange.model_validate(sweep["viewport"]),
                "sequence": sweep["sequence"],
                "sweep_id": sweep_id,
                "sweep": sweep,
            }
    raise ValueError(f"Unknown variant {name} in sweep {sweep_id}")


def resolve_case_variant(
    cases_dir: Path | str,
    case_id: str,
    spec: str,
    *,
    sweep: str | None = None,
) -> dict:
    """Resolve snapshot, reference, manual, sweep:ID/NAME or a bare sweep variant."""
    cases = Path(cases_dir).resolve()
    case_dir, case = _load_case(cases, case_id)
    sweep_id = sweep
    name = spec
    if spec.startswith("sweep:"):
        rest = spec[len("sweep:") :]
        if "/" not in rest:
            raise ValueError("Sweep variants use sweep:<sweep_id>/<variant>")
        sweep_id, name = rest.split("/", 1)
    elif sweep_id is None and spec in ("snapshot", "reference", "manual"):
        pass
    elif sweep_id is None:
        raise ValueError(
            "Use snapshot, reference, manual or sweep:<sweep_id>/<variant>, "
            "or pass --sweep for a sweep variant"
        )
    if sweep_id is not None:
        if spec in ("snapshot", "reference", "manual") and not spec.startswith("sweep:"):
            # A sweep may contain a variant with that name, but special names win only
            # when no sweep was requested explicitly.
            pass
        info = _sweep_variant_info(case_dir, sweep_id, name)
        return info
    request = _case_request(case)
    default_sequence = (request.get("selection") or {}).get("sequence") or "main"
    if spec == "snapshot":
        relative = case["project_file"]
        revision = case["snapshot_revision"]
        label = "snapshot"
    elif spec == "reference":
        relative = case["reference"]["file"]
        revision = case["reference"]["revision"]
        label = case["reference"].get("spec", "reference")
    else:
        if not case.get("manual"):
            raise ValueError(f"Case {case_id} has no manual reference variant")
        relative = case["manual"]["file"]
        revision = case["manual"]["revision"]
        label = case["manual"].get("spec", "manual")
    path = _project_path(case_dir, relative)
    project = _load_project_file(path)
    window = (
        FrameRange.model_validate(case["selection_window"])
        if case.get("selection_window")
        else None
    )
    return {
        "name": spec,
        "variant": {
            "name": spec,
            "kind": spec,
            "is_default": False,
            "source": label,
            "request_params": None,
            "params": None,
            "project_file": relative,
            "metadata": {},
            "affected": [],
            "preview_file": None,
            "preview": None,
        },
        "project": project,
        "project_file": path,
        "preview_file": None,
        "viewport": window,
        "sequence": default_sequence,
        "sweep_id": None,
        "sweep": None,
        "revision": revision,
    }


def _waveform(path: Path, bins: int = 64) -> dict:
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-f",
            "f32le",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            "Could not decode preview waveform: "
            + result.stderr.decode(errors="replace")[-500:]
        )
    samples = np.frombuffer(result.stdout, dtype=np.float32)
    if not len(samples):
        return {"samples": 0, "peak_db": None, "rms_db": None, "bins": []}
    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))

    def db(value: float) -> float:
        return round(max(-120.0, 20.0 * math.log10(max(value, 1e-9))), 2)

    edges = np.linspace(0, len(samples), bins + 1, dtype=int)
    envelope = []
    for left, right in zip(edges[:-1], edges[1:], strict=True):
        chunk = samples[left:right]
        if not len(chunk):
            envelope.append(-120.0)
            continue
        value = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2)))
        envelope.append(db(value))
    return {
        "samples": int(len(samples)),
        "peak_db": db(peak),
        "rms_db": db(rms),
        "bins": envelope,
    }


def _source_time_plot(project: Project, sequence: str, window: FrameRange) -> list[dict]:
    seq = project.sequence(sequence)
    rows = []
    for track in seq.tracks:
        for clip in track.clips:
            if clip.span.end <= window.start or clip.span.start >= window.end:
                continue
            lo = max(clip.span.start, window.start)
            hi = min(clip.span.end, window.end)
            count = max(2, min(13, hi - lo + 1))
            points = []
            for index in range(count):
                if count == 1:
                    frame = lo
                else:
                    frame = lo + round((hi - lo) * index / (count - 1))
                seconds = clip.map_time(frame, seq.fps)
                points.append([frame, round(float(seconds), 6)])
            rows.append(
                {
                    "track": track.id,
                    "kind": track.kind,
                    "clip": clip.id,
                    "asset": clip.asset,
                    "span": [lo, hi],
                    "source_in": str(clip.source_in),
                    "rate": str(clip.rate),
                    "points": points,
                }
            )
    return rows


def _style_font(style: Style, root: Path) -> tuple[ImageFont.FreeTypeFont | None, bool]:
    if style.font_file:
        candidate = (root / style.font_file).resolve()
        if candidate.is_relative_to(root.resolve()) and candidate.is_file():
            try:
                return (
                    ImageFont.truetype(
                        str(candidate), size=max(1, int(style.size)), index=style.font_index
                    ),
                    True,
                )
            except OSError:
                return None, False
    return None, False


def _measure_line(text: str, font, style: Style) -> float:
    if font is not None:
        width = float(font.getlength(text))
    else:
        width = float(len(text)) * style.size * 0.55
    width *= style.scale_x / 100.0
    if style.spacing and len(text) > 1:
        width += style.spacing * (len(text) - 1)
    return width


def _subtitle_bounds(project: Project, sequence: str, window: FrameRange, root: Path) -> list[dict]:
    seq = project.sequence(sequence)
    styles = {style.name: style for style in seq.styles}
    default_style = Style()
    rows = []
    for cue in seq.cues:
        if cue.span.end <= window.start or cue.span.start >= window.end:
            continue
        style = styles.get(cue.style, default_style)
        font, measured = _style_font(style, root)
        lines = cue.text.split("\n") or [""]
        widths = [_measure_line(line, font, style) for line in lines]
        text_width = max(widths) if widths else 0.0
        line_height = style.size * 1.18
        total_height = line_height * len(lines) + 2.0 * style.outline
        horizontal = (style.alignment - 1) % 3  # 0 left, 1 center, 2 right
        vertical = (style.alignment - 1) // 3  # 0 bottom, 1 middle, 2 top
        left_margin = style.margin_x
        right_margin = style.margin_x
        available = max(1.0, seq.width - left_margin - right_margin)
        width = min(available, max(text_width, 1.0))
        if horizontal == 0:
            x0 = left_margin
        elif horizontal == 2:
            x0 = seq.width - right_margin - width
        else:
            x0 = (seq.width - width) / 2.0
        if vertical == 0:
            y0 = seq.height - style.margin - total_height
        elif vertical == 2:
            y0 = style.margin
        else:
            y0 = (seq.height - total_height) / 2.0
        x1 = x0 + width
        y1 = y0 + total_height
        box = [
            round(max(0.0, min(1.0, x0 / seq.width)), 6),
            round(max(0.0, min(1.0, y0 / seq.height)), 6),
            round(max(0.0, min(1.0, x1 / seq.width)), 6),
            round(max(0.0, min(1.0, y1 / seq.height)), 6),
        ]
        rows.append(
            {
                "cue": cue.id,
                "span": cue.span.model_dump(mode="json"),
                "text": cue.text,
                "style": style.name,
                "box": box,
                "pixels": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                "measured": measured,
            }
        )
    return rows


def _union_window(
    infos: list[dict],
    projects: list[Project],
    sequences: tuple[str, str],
    explicit: FrameRange | dict | None,
) -> FrameRange:
    if explicit is not None:
        return FrameRange.model_validate(explicit)
    windows = [info["viewport"] for info in infos if info.get("viewport") is not None]
    if len(set(windows)) == 1:
        return windows[0]
    if windows:
        return FrameRange(
            start=min(item.start for item in windows),
            end=max(item.end for item in windows),
        )
    lengths = [project.sequence(seq_id).duration_frames for project, seq_id in zip(projects, sequences, strict=True)]
    return FrameRange(start=0, end=min(lengths))


def compare_case(
    cases_dir: Path | str,
    case_id: str,
    output: Path | str,
    a: str,
    b: str,
    *,
    sweep: str | None = None,
    blind: bool = True,
    seed: int = 0,
    gain_match: bool = True,
    wipe: bool = False,
    overwrite: bool = False,
    sequence: str | None = None,
    window: FrameRange | dict | None = None,
) -> dict:
    """Render two case variants with the shared viewer and tuning overlays."""
    output = Path(output).resolve()
    if output.suffix.lower() != ".html":
        raise ValueError("Choose an HTML output file")
    comparison_file = output.with_suffix(".json")
    if not overwrite and comparison_file.exists():
        raise FileExistsError(f"Comparison metadata already exists: {comparison_file}")
    cases = Path(cases_dir).resolve()
    case_dir, case = _load_case(cases, case_id)
    root = _case_root(case_dir, case)
    info_a = resolve_case_variant(cases, case_id, a, sweep=sweep)
    info_b = resolve_case_variant(cases, case_id, b, sweep=sweep)
    seq_a = sequence or info_a.get("sequence")
    seq_b = sequence or info_b.get("sequence")
    if seq_a != seq_b:
        raise ValueError("Both variants must use the same sequence")
    resolved_window = _union_window(
        [info_a, info_b],
        [info_a["project"], info_b["project"]],
        (seq_a, seq_b),
        window,
    )
    store = Store(root / "project.osc.json")
    overlays: dict[str, Any] = {
        "waveforms": {},
        "scopes": {},
        "source_time": {},
        "subtitle_bounds": {},
        "window": resolved_window.model_dump(mode="json"),
    }

    def build_extra(previews):
        for key, info in (("a", info_a), ("b", info_b)):
            preview_path = Path(previews[key])
            overlays["waveforms"][key] = _waveform(preview_path)
            scope_file = output.with_name(f"{output.stem}-{key}-scopes.png")
            inspect(
                info["project"],
                root,
                "scopes",
                scope_file,
                seq_a,
                FrameRange(start=resolved_window.start, end=resolved_window.start + 1),
                overwrite=True,
            )
            overlays["scopes"][key] = {"file": quote_file(scope_file.name)}
            overlays["source_time"][key] = _source_time_plot(
                info["project"], seq_a, resolved_window
            )
            overlays["subtitle_bounds"][key] = _subtitle_bounds(
                info["project"], seq_a, resolved_window, root
            )
        return {"overlays": overlays}

    result = compare(
        store,
        output,
        info_a["project"],
        info_b["project"],
        sequence=seq_a,
        window=resolved_window,
        blind=blind,
        seed=seed,
        gain_match=gain_match,
        wipe=wipe,
        overwrite=overwrite,
        names=(info_a["variant"]["name"], info_b["variant"]["name"]),
        root=root,
        extra=build_extra,
    )
    overlays = result.get("extra", {}).get("overlays", overlays)
    result["overlays"] = overlays
    result["comparison_file"] = str(comparison_file)
    result["format"] = COMPARE_FORMAT
    result["case_id"] = case_id
    result["sweep_id"] = info_a.get("sweep_id") or info_b.get("sweep_id")
    result["variant_info"] = {
        "a": {
            "name": info_a["variant"]["name"],
            "kind": info_a["variant"]["kind"],
            "params": info_a["variant"]["params"],
            "project_file": _relative_to_or_absolute(info_a["project_file"], case_dir),
            "preview_file": _preview_relative(info_a, case_dir),
            "metadata": info_a["variant"].get("metadata") or {},
            "source": info_a["variant"].get("source"),
        },
        "b": {
            "name": info_b["variant"]["name"],
            "kind": info_b["variant"]["kind"],
            "params": info_b["variant"]["params"],
            "project_file": _relative_to_or_absolute(info_b["project_file"], case_dir),
            "preview_file": _preview_relative(info_b, case_dir),
            "metadata": info_b["variant"].get("metadata") or {},
            "source": info_b["variant"].get("source"),
        },
    }
    result["variants"] = result["variant_info"]
    result["project_root"] = str(root)
    result["sequence"] = seq_a
    _atomic_json(comparison_file, result)
    return result


def quote_file(name: str) -> str:
    from urllib.parse import quote

    return quote(name)


def _relative_to_or_absolute(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def _preview_relative(info: dict, case_dir: Path) -> str | None:
    path = info.get("preview_file")
    if path is None:
        return None
    return _relative_to_or_absolute(Path(path), case_dir)


def _param_diff(before: dict | None, after: dict | None) -> dict:
    before = before or {}
    after = after or {}
    diff = {}
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            diff[key] = {"from": before.get(key), "to": after.get(key)}
    return diff


def _diff_map(chosen: dict | None, other: dict | None) -> dict:
    return _param_diff(other, chosen)


def _comparison_variants(info: dict) -> dict[str, dict]:
    return {
        "a": info["variant_info"]["a"],
        "b": info["variant_info"]["b"],
    }


def record_decision(
    cases_dir: Path | str,
    case_id: str,
    *,
    comparison: Path | str | None = None,
    a: str | None = None,
    b: str | None = None,
    sweep: str | None = None,
    choice: str,
    reason: str = "",
    manual_diff: dict | None = None,
    correction_seconds: float | None = None,
    editor: str | None = None,
    speaker: str | None = None,
) -> dict:
    """Record an A/B/tie/reject decision and preserve the winning project."""
    if choice not in ("a", "b", "tie", "reject_both"):
        raise ValueError("choice must be a, b, tie or reject_both")
    cases = Path(cases_dir).resolve()
    case_dir, case = _load_case(cases, case_id)
    comparison_data: dict | None = None
    if comparison is not None:
        path = Path(comparison)
        comparison_data = _load_json(path, "comparison")
        if comparison_data.get("format") != COMPARE_FORMAT:
            raise ValueError("Unsupported comparison file format")
        if comparison_data.get("case_id") != case_id:
            raise ValueError("Comparison belongs to a different case")
        variants = _comparison_variants(comparison_data)
    else:
        if a is None or b is None:
            raise ValueError("Provide --comparison or both variant names")
        info_a = resolve_case_variant(cases, case_id, a, sweep=sweep)
        info_b = resolve_case_variant(cases, case_id, b, sweep=sweep)
        variants = {
            "a": {
                "name": info_a["variant"]["name"],
                "kind": info_a["variant"]["kind"],
                "params": info_a["variant"]["params"],
                "project_file": _relative_to_or_absolute(info_a["project_file"], case_dir),
                "metadata": info_a["variant"].get("metadata") or {},
            },
            "b": {
                "name": info_b["variant"]["name"],
                "kind": info_b["variant"]["kind"],
                "params": info_b["variant"]["params"],
                "project_file": _relative_to_or_absolute(info_b["project_file"], case_dir),
                "metadata": info_b["variant"].get("metadata") or {},
            },
        }
        comparison_data = None
    decisions_path = case_dir / "decisions.json"
    if decisions_path.exists():
        existing = _load_json(decisions_path, "decisions")
        decisions = existing.get("decisions", [])
        if not isinstance(decisions, list):
            raise ValueError("decisions.json is malformed")
    else:
        decisions = []
    index = len(decisions) + 1
    winner_key = choice if choice in ("a", "b") else None
    loser_key = {"a": "b", "b": "a"}.get(choice) if winner_key else None
    chosen = variants[winner_key] if winner_key else None
    other = variants[loser_key] if loser_key else None
    if correction_seconds is not None:
        if (
            isinstance(correction_seconds, bool)
            or not isinstance(correction_seconds, (int, float))
            or not math.isfinite(correction_seconds)
            or correction_seconds < 0
        ):
            raise ValueError("correction_seconds must be a finite non-negative number")
        correction_seconds = float(correction_seconds)
    manual = _json_value(manual_diff or {}, "manual_diff")
    if not isinstance(manual, dict):
        raise ValueError("manual_diff must be a JSON object")
    parameter_diff = {}
    if chosen and other:
        parameter_diff = _diff_map(chosen.get("params"), other.get("params"))
    preview_cost_ms = 0.0
    preview_cost = {}
    if comparison_data is not None:
        for key in ("a", "b"):
            info = comparison_data.get("variant_info", {}).get(key, {})
            preview_file = info.get("preview_file")
            if not preview_file:
                continue
            project_file = info.get("project_file")
            if project_file and project_file.startswith("sweeps/"):
                sweep_dir = case_dir / Path(project_file).parent.parent
                manifest_path = sweep_dir / "sweep.json"
                if manifest_path.is_file():
                    manifest = _load_json(manifest_path, "sweep")
                    for variant in manifest.get("variants", []):
                        if variant.get("name") == info.get("name"):
                            preview_cost[key] = variant.get("preview")
                            break
            if preview_cost.get(key):
                preview_cost_ms += float(preview_cost[key].get("render_ms") or 0.0)
    winner_file = None
    if chosen:
        winner_dir = case_dir / "winners"
        winner_dir.mkdir(parents=True, exist_ok=True)
        winner_target = winner_dir / f"decision-{index}.osc.json"
        project_file = Path(chosen["project_file"])
        if not project_file.is_absolute():
            project_file = case_dir / project_file
        if not project_file.is_file():
            raise FileNotFoundError(project_file)
        shutil.copyfile(project_file, winner_target)
        winner_file = winner_target.relative_to(case_dir).as_posix()
    decision = {
        "format": DECISION_FORMAT,
        "index": index,
        "case_id": case_id,
        "sweep_id": comparison_data.get("sweep_id") if comparison_data else sweep,
        "comparison_file": str(Path(comparison)) if comparison is not None else None,
        "choice": choice,
        "winner": (
            {
                "key": winner_key,
                "name": chosen["name"],
                "kind": chosen.get("kind"),
                "params": chosen.get("params"),
                "metadata": chosen.get("metadata") or {},
            }
            if chosen
            else None
        ),
        "loser": (
            {
                "key": loser_key,
                "name": other["name"],
                "kind": other.get("kind"),
                "params": other.get("params"),
            }
            if other
            else None
        ),
        "variant_names": {key: value["name"] for key, value in variants.items()},
        "reason": str(reason or ""),
        "manual_diff": manual,
        "parameter_diff": parameter_diff,
        "correction_seconds": correction_seconds,
        "editor": editor or case.get("editor"),
        "material": case.get("material"),
        "source_session": case.get("source_session"),
        "speaker": speaker if speaker is not None else case.get("speaker"),
        "preview_cost_ms": round(preview_cost_ms, 3),
        "preview_cost": preview_cost,
        "winner_project_file": winner_file,
    }
    decisions.append(decision)
    _atomic_json(decisions_path, {"format": DECISION_FORMAT, "case_id": case_id, "decisions": decisions})
    return decision


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        raise ValueError("Percentile requires values")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _bootstrap_median_ci(
    values: list[float], *, seed: int = 0, samples: int = 400
) -> list[float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    medians = [
        statistics.median(rng.choices(values, k=len(values))) for _ in range(samples)
    ]
    medians.sort()
    low = medians[max(0, int(0.025 * (samples - 1)))]
    high = medians[min(samples - 1, int(0.975 * (samples - 1)))]
    return [round(low, 6), round(high, 6)]


def _is_regression(decision: dict) -> bool:
    if decision.get("choice") == "reject_both":
        return True
    winner = decision.get("winner")
    loser = decision.get("loser")
    if not winner or not loser:
        return False
    winner_name = winner.get("name")
    loser_name = loser.get("name")
    baseline_names = {"default", "reference", "manual"}
    return winner_name in baseline_names and loser_name not in baseline_names


def _group_stats(decisions: list[dict]) -> dict:
    correction = [
        float(item["correction_seconds"])
        for item in decisions
        if item.get("correction_seconds") is not None
    ]
    costs = [float(item.get("preview_cost_ms") or 0.0) for item in decisions]
    count = len(decisions)
    choice_counts = {
        key: sum(1 for item in decisions if item.get("choice") == key)
        for key in ("a", "b", "tie", "reject_both")
    }
    discard = choice_counts["reject_both"]
    discard_rate = discard / count if count else 0.0
    discard_se = (
        math.sqrt(discard_rate * (1.0 - discard_rate) / count) if count else 0.0
    )
    median_correction = statistics.median(correction) if correction else None
    upper_tail = _percentile(correction, 0.9) if correction else None
    median_ci = _bootstrap_median_ci(correction)
    regressions = [
        {
            "case_id": item.get("case_id"),
            "decision": item.get("index"),
            "choice": item.get("choice"),
            "winner": (item.get("winner") or {}).get("name"),
            "loser": (item.get("loser") or {}).get("name"),
            "reason": item.get("reason", ""),
        }
        for item in decisions
        if _is_regression(item)
    ]
    return {
        "decision_count": count,
        "comparison_count": len(
            {
                item.get("comparison_file")
                for item in decisions
                if item.get("comparison_file")
            }
        ),
        "choice_counts": choice_counts,
        "discard_count": discard,
        "discard_rate": round(discard_rate, 6),
        "discard_rate_se": round(discard_se, 6),
        "tie_rate": round(choice_counts["tie"] / count, 6) if count else 0.0,
        "correction_samples": len(correction),
        "median_correction_seconds": (
            round(float(median_correction), 6) if median_correction is not None else None
        ),
        "upper_tail_correction_seconds": (
            round(float(upper_tail), 6) if upper_tail is not None else None
        ),
        "preview_cost_ms": {
            "total": round(sum(costs), 3),
            "median": round(statistics.median(costs), 3) if costs else 0.0,
        },
        "uncertainty": {
            "median_correction_ci95": median_ci,
            "discard_rate_se": round(discard_se, 6),
        },
        "regressions": regressions,
    }


def report_cases(
    cases_dir: Path | str,
    *,
    case_id: str | None = None,
    material: str | None = None,
    source_session: str | None = None,
    speaker: str | None = None,
    editor: str | None = None,
) -> dict:
    """Aggregate recorded decisions by material, source session, speaker and editor."""
    cases = Path(cases_dir).resolve()
    if case_id is not None:
        directory, case = _load_case(cases, case_id)
        case_dirs = [directory]
        case_filter = {case_id}
        case_meta = {case_id: case}
    else:
        case_dirs = (
            sorted(path for path in cases.iterdir() if path.is_dir() and (path / "case.json").is_file())
            if cases.is_dir()
            else []
        )
        case_filter = None
        case_meta = {}
    records: list[dict] = []
    for directory in case_dirs:
        manifest = (
            case_meta.get(directory.name)
            or _load_json(directory / "case.json", f"case {directory.name}")
        )
        decisions_path = directory / "decisions.json"
        if not decisions_path.is_file():
            continue
        data = _load_json(decisions_path, "decisions")
        for decision in data.get("decisions", []):
            if case_filter is not None and decision.get("case_id") not in case_filter:
                continue
            item = {
                **decision,
                "case_id": directory.name,
                "material": decision.get("material") or manifest.get("material"),
                "source_session": decision.get("source_session")
                or manifest.get("source_session"),
                "speaker": decision.get("speaker") or manifest.get("speaker"),
                "editor": decision.get("editor") or manifest.get("editor"),
                "intent": manifest.get("intent", ""),
            }
            if material is not None and item.get("material") != material:
                continue
            if source_session is not None and item.get("source_session") != source_session:
                continue
            if speaker is not None and item.get("speaker") != speaker:
                continue
            if editor is not None and item.get("editor") != editor:
                continue
            records.append(item)
    groups: dict[tuple, list[dict]] = {}
    for item in records:
        key = (
            item.get("material") or "unspecified",
            item.get("source_session") or "unspecified",
            item.get("speaker") or "unspecified",
            item.get("editor") or "unspecified",
        )
        groups.setdefault(key, []).append(item)
    group_rows = []
    for (material_name, session_name, speaker_name, editor_name), items in sorted(groups.items()):
        group_rows.append(
            {
                "material": material_name,
                "source_session": session_name,
                "speaker": speaker_name,
                "editor": editor_name,
                **_group_stats(items),
            }
        )
    return {
        "format": REPORT_FORMAT,
        "case_id": case_id,
        "decision_count": len(records),
        "summary": _group_stats(records),
        "groups": group_rows,
        "decisions": [
            {
                "case_id": item["case_id"],
                "decision": item.get("index"),
                "choice": item.get("choice"),
                "winner": (item.get("winner") or {}).get("name"),
                "loser": (item.get("loser") or {}).get("name"),
                "reason": item.get("reason", ""),
                "correction_seconds": item.get("correction_seconds"),
                "manual_diff": item.get("manual_diff", {}),
                "parameter_diff": item.get("parameter_diff", {}),
                "preview_cost_ms": item.get("preview_cost_ms", 0.0),
                "regression": _is_regression(item),
                "material": item.get("material"),
                "source_session": item.get("source_session"),
                "speaker": item.get("speaker"),
                "editor": item.get("editor"),
                "winner_project_file": item.get("winner_project_file"),
            }
            for item in records
        ],
    }


def _bump_version(version: str) -> str:
    match = _VERSION.match(version)
    if not match:
        raise ValueError(f"Unsupported component version: {version}")
    major, minor, patch, suffix = match.groups()
    return f"{major}.{minor}.{int(patch) + 1}{suffix}"


def _manifest_params(schema: dict) -> dict:
    properties = schema.get("properties") or {}
    units = {}
    for name in sorted(properties):
        prop = properties[name] or {}
        entry: dict[str, Any] = {
            "description": prop.get("description", ""),
        }
        for key in (
            "type",
            "default",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "enum",
            "const",
        ):
            if key in prop:
                entry[key] = prop[key]
        units[name] = entry
    return units


def _example_expected(metadata: dict) -> dict:
    expected = {}
    for key in sorted(metadata):
        value = metadata[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            expected[key] = value
        elif isinstance(value, list) and len(value) <= 3:
            encoded = json.dumps(value, ensure_ascii=False)
            if len(encoded) <= 120:
                expected[key] = value
        elif isinstance(value, dict) and len(value) <= 3:
            encoded = json.dumps(value, ensure_ascii=False)
            if len(encoded) <= 120:
                expected[key] = value
        if len(expected) >= 4:
            break
    if not expected:
        expected["fallback"] = bool(metadata.get("fallback", False))
    return expected


def _update_manifest_text(
    text: str,
    *,
    new_version: str,
    presets: list[str],
) -> str:
    if not _VERSION_LINE.search(text):
        raise ValueError("component.toml is missing a single-line version declaration")
    updated = _VERSION_LINE.sub(f'version = "{new_version}"', text, count=1)
    formatted = "presets = [" + ", ".join(json.dumps(name) for name in presets) + "]"
    if _PRESET_LINE.search(updated):
        updated = _PRESET_LINE.sub(formatted, updated, count=1)
    else:
        updated = updated.rstrip() + "\n" + formatted + "\n"
    return updated


def _local_package_dir(root: Path, component: str) -> Path:
    parts = [part for part in component.split(".") if part]
    if len(parts) < 2:
        parts = [*parts, "component"]
    return root / ".osc" / "components" / parts[-2] / parts[-1]


def promote_preset(
    cases_dir: Path | str,
    case_id: str,
    preset_name: str,
    *,
    decision: int | None = None,
    package_dir: Path | str | None = None,
    description: str | None = None,
    use_conditions: list[str] | tuple[str, ...] | None = None,
    fallback_condition: str | None = None,
    fallback_preset: str | None = None,
) -> dict:
    """Write a tuned preset, units, conditions, fallback, example and rollback history."""
    _safe_name(preset_name, "preset name")
    cases = Path(cases_dir).resolve()
    case_dir, case = _load_case(cases, case_id)
    root = _case_root(case_dir, case)
    decisions_path = case_dir / "decisions.json"
    if not decisions_path.is_file():
        raise ValueError("Record a decision before promoting a preset")
    decision_list = _load_json(decisions_path, "decisions").get("decisions", [])
    if not decision_list:
        raise ValueError("Record a decision before promoting a preset")
    if decision is None:
        selected = decision_list[-1]
    else:
        if isinstance(decision, bool) or not isinstance(decision, int):
            raise ValueError("decision must be an integer decision index")
        matches = [item for item in decision_list if item.get("index") == decision]
        if not matches:
            raise ValueError(f"Unknown decision index: {decision}")
        selected = matches[0]
    winner = selected.get("winner")
    if not winner or selected.get("choice") not in ("a", "b"):
        raise ValueError("Cannot promote a tie or rejected decision")
    params = winner.get("params")
    if not isinstance(params, dict) or not params:
        raise ValueError("Winning variant has no component parameters to promote")
    request = _case_request(case)
    component = request["component"]
    registry = Registry(root)
    source_entry = registry.entry(component)
    target = (
        Path(package_dir).resolve()
        if package_dir is not None
        else _local_package_dir(root, component).resolve()
    )
    if target.exists():
        if not (target / "component.toml").is_file():
            raise ValueError(f"Package directory has no component.toml: {target}")
        existing_manifest = inspect_package(target)
        if existing_manifest.id != component:
            raise ValueError(
                f"Package directory contains {existing_manifest.id}, not {component}"
            )
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            source_entry.directory,
            target,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    current_manifest = inspect_package(target)
    params_class = registry.load_params_class(component)
    validated_params = params_class.model_validate(params).model_dump(mode="json")
    schema = registry.describe(component, ["schema"])["schema"]
    units = _manifest_params(schema)
    old_version = current_manifest.version
    new_version = _bump_version(old_version)
    presets_dir = target / "presets"
    presets_dir.mkdir(parents=True, exist_ok=True)
    history_dir = presets_dir / ".history"
    previous_data = None
    history_file = None
    old_json = presets_dir / f"{preset_name}.json"
    old_toml = presets_dir / f"{preset_name}.toml"
    previous_path = old_json if old_json.is_file() else old_toml if old_toml.is_file() else None
    if previous_path is not None:
        previous_data = (
            json.loads(previous_path.read_text(encoding="utf8"))
            if previous_path.suffix == ".json"
            else registry.raw_preset_data(component, preset_name)
        )
        history_dir.mkdir(parents=True, exist_ok=True)
        history_file = history_dir / f"{preset_name}-{old_version}.json"
        suffix = 2
        while history_file.exists():
            history_file = history_dir / f"{preset_name}-{old_version}-{suffix}.json"
            suffix += 1
        history_file.write_text(
            json.dumps(previous_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf8",
        )
        if old_toml.is_file():
            old_toml.unlink()
    preset_names = list(current_manifest.presets)
    if preset_name not in preset_names:
        preset_names.append(preset_name)
    if fallback_preset is None:
        candidates = [name for name in preset_names if name != preset_name]
        if case["request"].get("preset") in candidates:
            fallback_preset = case["request"]["preset"]
        elif "default" in candidates:
            fallback_preset = "default"
        elif candidates:
            fallback_preset = candidates[0]
    elif fallback_preset != preset_name and fallback_preset not in preset_names:
        raise ValueError(f"Unknown fallback preset: {fallback_preset}")
    if fallback_preset == preset_name:
        raise ValueError("Fallback preset must differ from the promoted preset")
    if fallback_preset is None and not fallback_condition:
        raise ValueError("Provide fallback_preset or fallback_condition")
    conditions = [str(item) for item in (use_conditions or []) if str(item).strip()]
    if not conditions:
        hints = []
        if case.get("material"):
            hints.append(f"Material: {case['material']}")
        if case.get("source_session"):
            hints.append(f"Source session: {case['source_session']}")
        if case.get("intent"):
            hints.append(f"Intent: {case['intent']}")
        conditions = hints or ["Apply to matching source material and selection only."]
    fallback = {
        "preset": fallback_preset,
        "condition": fallback_condition
        or (
            f"Fall back to {fallback_preset} when inputs differ from the tuned use conditions."
            if fallback_preset
            else "Fall back to manual editing when the tuned conditions do not hold."
        ),
    }
    description_text = description or (
        f"Tuned {component} preset from case {case_id} (decision {selected.get('index')})."
    )
    example_name = f"tune-{preset_name}"
    example = {
        "description": description_text,
        "project": Store(case_dir / "snapshot.osc.json").load().model_dump(mode="json"),
        "request": {
            "component": component,
            "preset": preset_name,
            "instance": request.get("instance") or f"tuned-{re.sub('[^A-Za-z0-9_]+', '-', preset_name)}",
            "selection": request.get("selection") or {},
            "params": {},
            "tokens": request.get("tokens") or {},
            "inputs": request.get("inputs") or {},
            "speech_seconds": request.get("speech_seconds") or [],
        },
        "expected": _example_expected(winner.get("metadata") or {}),
    }
    change_summary = {
        "format": "openscissors.tune.promotion/1",
        "case_id": case_id,
        "decision": selected.get("index"),
        "component": component,
        "preset": preset_name,
        "previous_version": old_version,
        "new_version": new_version,
        "params": validated_params,
        "parameter_diff": selected.get("parameter_diff", {}),
        "manual_diff": selected.get("manual_diff", {}),
        "reason": selected.get("reason", ""),
        "correction_seconds": selected.get("correction_seconds"),
        "use_conditions": conditions,
        "fallback": fallback,
        "change": _param_diff(
            previous_data.get("params", {}) if isinstance(previous_data, dict) else {},
            validated_params,
        ),
        "previous_preset": previous_data,
        "history_file": (
            history_file.relative_to(target).as_posix() if history_file is not None else None
        ),
        "example_file": f"examples/{example_name}.json",
    }
    preset_payload = {
        "version": 1,
        "description": description_text,
        "params": validated_params,
        "tokens": request.get("tokens") or {},
        "units": units,
        "use_conditions": conditions,
        "fallback": fallback,
        "example": f"examples/{example_name}.json",
        "change_summary": change_summary,
        "rollback": {
            "previous_version": old_version,
            "history_file": change_summary["history_file"],
            "previous_preset": previous_data,
        },
    }
    _write_json(old_json, preset_payload)
    changes_path = presets_dir / f"{preset_name}.changes.json"
    _write_json(changes_path, change_summary)
    examples_dir = target / "examples"
    examples_dir.mkdir(parents=True, exist_ok=True)
    _write_json(examples_dir / f"{example_name}.json", example)
    manifest_path = target / "component.toml"
    manifest_text = manifest_path.read_text(encoding="utf8")
    manifest_path.write_text(
        _update_manifest_text(
            manifest_text, new_version=new_version, presets=sorted(set(preset_names))
        ),
        encoding="utf8",
    )
    updated_manifest = inspect_package(target)
    if updated_manifest.version != new_version:
        raise ValueError("Promoted component manifest version did not update")
    promoted_registry = Registry(root)
    promoted_registry.load_preset_data(component, preset_name)
    promoted_registry.load_params_class(component).model_validate(validated_params)
    return {
        "format": "openscissors.tune.promotion/1",
        "case_id": case_id,
        "decision": selected.get("index"),
        "component": component,
        "preset": preset_name,
        "package_dir": str(target),
        "preset_file": str(old_json),
        "change_summary_file": str(changes_path),
        "example_file": str(examples_dir / f"{example_name}.json"),
        "previous_version": old_version,
        "new_version": new_version,
        "history_file": str(history_file) if history_file is not None else None,
        "fallback": fallback,
        "use_conditions": conditions,
        "change_summary": change_summary,
    }


def _cli_json(value, label: str, expected: type | None = None):
    if value is None:
        return None
    text = str(value).strip()
    if text.startswith("@"):
        raw = Path(text[1:]).read_text(encoding="utf8")
    elif text.startswith(("{", "[")):
        raw = text
    elif Path(text).is_file():
        raw = Path(text).read_text(encoding="utf8")
    else:
        raw = text
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for {label}: {exc}") from exc
    if expected is not None and not isinstance(parsed, expected):
        raise ValueError(f"{label} must be a JSON {expected.__name__}")
    return parsed


def _selection_from_args(args, project: Project) -> dict:
    ingredients = any(
        [
            getattr(args, "selection", None),
            getattr(args, "tracks", None),
            getattr(args, "clips", None),
            getattr(args, "assets", None),
            getattr(args, "roles", None),
            getattr(args, "observations", None),
            getattr(args, "occurrences", None),
            getattr(args, "window", None) is not None,
            getattr(args, "sequence", None) is not None,
        ]
    )
    if not ingredients:
        return {}
    if args.selection:
        if any(
            [
                args.tracks,
                args.clips,
                args.assets,
                args.roles,
                args.observations,
                args.occurrences,
                args.window is not None,
                args.sequence is not None,
            ]
        ):
            raise ValueError("Use --selection or individual selection flags, not both")
        return _cli_json(args.selection, "selection", dict)
    sequence = args.sequence or "main"
    selection = {
        "sequence": sequence,
        "tracks": list(args.tracks or []),
        "clips": list(args.clips or []),
        "assets": list(args.assets or []),
        "roles": {},
        "observations": list(args.observations or []),
        "occurrences": {},
    }
    for item in args.roles or []:
        if "=" not in item:
            raise ValueError("Role mappings must use NAME=VALUE")
        name, value = item.split("=", 1)
        selection["roles"][name.strip()] = value.strip()
    for item in args.occurrences or []:
        if "=" not in item:
            raise ValueError("Occurrence overrides must use OBSERVATION=INDEX")
        name, value = item.split("=", 1)
        selection["occurrences"][name.strip()] = int(value.strip())
    if args.window is not None:
        seq = project.sequence(sequence)
        selection["range"] = {
            "start": seq.resolve_time(args.window[0]),
            "end": seq.resolve_time(args.window[1]),
        }
    return selection


def _resolve_cases_dir(args, store: Store) -> Path:
    return _case_dir(getattr(args, "cases_dir", None), store)


def add_commands(commands) -> None:
    cli = commands.add_parser(
        "tune",
        help="Development workbench for reproducible tuning cases, sweeps and reports",
    )
    sub = cli.add_subparsers(dest="tune_action", required=True)

    def add_cases(parser):
        parser.add_argument("--cases-dir", type=Path, help="Override the cases directory")

    case = sub.add_parser("case", help="Snapshot a project, request and intent as a case")
    case.add_argument("case_id")
    case.add_argument("component")
    case.add_argument("--instance")
    case.add_argument("--preset")
    case.add_argument("--selection", help="ComponentSelection JSON object or @file")
    case.add_argument("--params", help="Parameter overrides as JSON object or @file")
    case.add_argument("--tokens", help="Token overrides as JSON object or @file")
    case.add_argument("--inputs", help="Component inputs as JSON object or @file")
    case.add_argument("--speech-seconds", help="Speech regions JSON list")
    case.add_argument("--sequence")
    case.add_argument("--track", "--tracks", dest="tracks", action="append", default=None)
    case.add_argument("--clip", "--clips", dest="clips", action="append", default=None)
    case.add_argument("--asset", "--assets", dest="assets", action="append", default=None)
    case.add_argument("--role", "--roles", dest="roles", action="append", default=None)
    case.add_argument("--observation", "--observations", dest="observations", action="append", default=None)
    case.add_argument("--occurrence", "--occurrences", dest="occurrences", action="append", default=None)
    case.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    case.add_argument("--intent", default="")
    case.add_argument("--material")
    case.add_argument("--source-session")
    case.add_argument("--speaker")
    case.add_argument("--editor")
    case.add_argument("--protected", action="append", default=[])
    case.add_argument("--reference", help="Variant spec for the editorial reference")
    case.add_argument("--manual", help="Variant spec for a manually edited reference")
    add_cases(case)

    sweep = sub.add_parser("sweep", help="Generate and preview isolated candidate edits")
    sweep.add_argument("case_id")
    sweep.add_argument("--id", dest="sweep_id", default="sweep")
    sweep.add_argument("--grid", help="Parameter grid JSON object: name -> values")
    sweep.add_argument("--settings", help="Explicit parameter override list JSON")
    sweep.add_argument("--context-seconds", type=float, default=2.0)
    sweep.add_argument(
        "--render-previews",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Render changed windows plus context for each variant",
    )
    add_cases(sweep)

    comparison = sub.add_parser("compare", help="Synchronized A/B comparison with tuning overlays")
    comparison.add_argument("case_id")
    comparison.add_argument("output", type=Path)
    comparison.add_argument("a")
    comparison.add_argument("b")
    comparison.add_argument("--sweep")
    comparison.add_argument(
        "--blind", action=argparse.BooleanOptionalAction, default=True
    )
    comparison.add_argument("--seed", type=int, default=0)
    comparison.add_argument(
        "--gain-match", action=argparse.BooleanOptionalAction, default=True
    )
    comparison.add_argument("--wipe", action="store_true")
    comparison.add_argument("--sequence")
    comparison.add_argument("--range", dest="window", nargs=2, metavar=("START", "END"))
    comparison.add_argument("--overwrite", action="store_true")
    add_cases(comparison)

    record = sub.add_parser("record", help="Record a preference, reason and correction time")
    record.add_argument("case_id")
    record.add_argument("--comparison", type=Path)
    record.add_argument("--a")
    record.add_argument("--b")
    record.add_argument("--sweep")
    record.add_argument("--choice", choices=["a", "b", "tie", "reject_both"], required=True)
    record.add_argument("--reason", default="")
    record.add_argument("--manual-diff", help="Manual parameter diff JSON object")
    record.add_argument("--correction-seconds", type=float)
    record.add_argument("--editor")
    record.add_argument("--speaker")
    add_cases(record)

    report = sub.add_parser("report", help="Aggregate recorded tuning evidence")
    report.add_argument("case_id", nargs="?")
    report.add_argument("--material")
    report.add_argument("--source-session")
    report.add_argument("--speaker")
    report.add_argument("--editor")
    add_cases(report)

    promote = sub.add_parser("promote", help="Write a tuned preset with rollback history")
    promote.add_argument("case_id")
    promote.add_argument("--preset", dest="preset_name", required=True)
    promote.add_argument("--decision", type=int)
    promote.add_argument("--package-dir", type=Path)
    promote.add_argument("--description")
    promote.add_argument("--use-condition", action="append", default=None)
    promote.add_argument("--fallback")
    promote.add_argument("--fallback-preset")
    add_cases(promote)


def execute(store: Store, args) -> dict:
    action = args.tune_action
    cases = _resolve_cases_dir(args, store)
    if action == "case":
        project = store.load()
        request_params = _cli_json(args.params, "params", dict)
        request_tokens = _cli_json(args.tokens, "tokens", dict)
        request_inputs = _cli_json(args.inputs, "inputs", dict)
        speech = _cli_json(args.speech_seconds, "speech_seconds", list) if args.speech_seconds else []
        return create_case(
            store,
            args.case_id,
            args.component,
            preset=args.preset,
            instance=args.instance,
            selection=_selection_from_args(args, project),
            params=request_params,
            tokens=request_tokens,
            inputs=request_inputs,
            speech_seconds=speech,
            intent=args.intent,
            material=args.material,
            source_session=args.source_session,
            speaker=args.speaker,
            editor=args.editor,
            protected=args.protected,
            reference=args.reference,
            manual=args.manual,
            cases_dir=cases,
        )
    if action == "sweep":
        grid = _cli_json(args.grid, "grid", dict)
        settings = _cli_json(args.settings, "settings", list)
        return sweep_case(
            cases,
            args.case_id,
            args.sweep_id,
            grid=grid,
            settings=settings,
            context_seconds=args.context_seconds,
            render_previews=args.render_previews,
        )
    if action == "compare":
        window = None
        if args.window is not None:
            _, case = _load_case(cases, args.case_id)
            project = _load_project_file(_project_path(cases / args.case_id, case["project_file"]))
            sequence = args.sequence or (
                (_case_request(case).get("selection") or {}).get("sequence") or "main"
            )
            seq = project.sequence(sequence)
            window = FrameRange(
                start=seq.resolve_time(args.window[0]),
                end=seq.resolve_time(args.window[1]),
            )
        return compare_case(
            cases,
            args.case_id,
            args.output,
            args.a,
            args.b,
            sweep=args.sweep,
            blind=args.blind,
            seed=args.seed,
            gain_match=args.gain_match,
            wipe=args.wipe,
            overwrite=args.overwrite,
            sequence=args.sequence,
            window=window,
        )
    if action == "record":
        manual_diff = _cli_json(args.manual_diff, "manual_diff", dict)
        return record_decision(
            cases,
            args.case_id,
            comparison=args.comparison,
            a=args.a,
            b=args.b,
            sweep=args.sweep,
            choice=args.choice,
            reason=args.reason,
            manual_diff=manual_diff,
            correction_seconds=args.correction_seconds,
            editor=args.editor,
            speaker=args.speaker,
        )
    if action == "report":
        return report_cases(
            cases,
            case_id=args.case_id,
            material=args.material,
            source_session=args.source_session,
            speaker=args.speaker,
            editor=args.editor,
        )
    if action == "promote":
        return promote_preset(
            cases,
            args.case_id,
            args.preset_name,
            decision=args.decision,
            package_dir=args.package_dir,
            description=args.description,
            use_conditions=args.use_condition,
            fallback_condition=args.fallback,
            fallback_preset=args.fallback_preset,
        )
    raise ValueError(f"Unknown tune action: {action}")
