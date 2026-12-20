"""Generate reproducible evidence for all bundled catalog components.

The script validates every manifest, params schema, preset and example, then
exercises the package examples and every bundled preset recipe against one
shared synthetic media fixture. Evidence stays separated:

* schema validity: manifests, params models, presets, skills and examples;
* synthetic-media behavior: plan and store-commit results on generated media
  (explicitly not real-footage evidence);
* real media and editorial preference: recorded as uncollected.

Each recipe records its example source, recovery path extracted from SKILL.md,
and editable output (owned fields or timeline operations plus commit round
trip). Components are ranked by documented frequency-of-use and correction-cost
proxies; those proxies are heuristics, not measured usage.

    python examples/catalog_evidence.py demo/catalog-evidence
    python examples/catalog_evidence.py demo/catalog-evidence --quick
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from openscissors.components import (
    BUNDLED_PACKAGES,
    Registry,
    inspect_instances,
    plan_component,
)
from openscissors.edit import ComponentEdit
from openscissors.model import Project
from openscissors.store import Store

EVIDENCE_FORMAT = "openscissors.catalog.evidence/1"
FIXTURE_FORMAT = "openscissors.catalog.fixture/1"
SECONDS = 12
FPS = 24
WIDTH = 64
HEIGHT = 48
SAMPLE_RATE = 48000

VIDEO_FILES = {
    "cam.mov": ("0x1E64C8", 330),
    "take2.mov": ("0x2E9C58", 294),
    "cama.mov": ("0x9C1E58", 262),
    "camb.mov": ("0x8C6A1E", 247),
    "action.mov": ("0x5A3CC8", 392),
}
AUDIO_FILES = {
    "voice.wav": 330,
    "mic.wav": 260,
    "score.wav": 220,
    "mix.wav": 196,
    "music.wav": 174,
    "talk.wav": 392,
    "tone.wav": 440,
}
REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_SOURCES = ("docs/WORKFLOWS.md", "examples/deliver_briefs.py")
RECOVERY_HEADING_WORDS = (
    "repair",
    "fallback",
    "contraindic",
    "failure",
    "ownership",
    "inspection",
)


def _ffmpeg(*args: Any) -> None:
    subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-n", *map(str, args)])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf8",
    )


def generate_fixture(folder: Path) -> dict[str, Any]:
    """Create the shared deterministic synthetic fixture and return its manifest."""
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}
    for name, (color, hz) in VIDEO_FILES.items():
        target = folder / name
        _ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={WIDTH}x{HEIGHT}:r={FPS}:d={SECONDS}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate={SAMPLE_RATE}:duration={SECONDS}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "pcm_s16le",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            target,
        )
        files[name] = _sha256(target)
    for name, hz in AUDIO_FILES.items():
        target = folder / name
        _ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate={SAMPLE_RATE}:duration={SECONDS}",
            "-fflags",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:a",
            "pcm_s16le",
            target,
        )
        files[name] = _sha256(target)
    return {
        "format": FIXTURE_FORMAT,
        "label": "synthetic",
        "duration_seconds": SECONDS,
        "width": WIDTH,
        "height": HEIGHT,
        "fps": FPS,
        "sample_rate": SAMPLE_RATE,
        "files": [
            {
                "name": name,
                "bytes": (folder / name).stat().st_size,
                "sha256": digest,
            }
            for name, digest in sorted(files.items())
        ],
    }


def _skill_sections(skill: str) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    title = ""
    for line in skill.splitlines():
        if line.startswith("## "):
            if current is not None:
                sections.append((title, current))
            title = line[3:].strip()
            current = []
        elif current is not None:
            current.append(line)
    if current is not None:
        sections.append((title, current))
    return sections


def recovery_path(skill: str) -> dict[str, Any]:
    """Extract repair, fallback, contraindication and ownership guidance."""
    sections = _skill_sections(skill)
    relevant = [
        (heading, lines)
        for heading, lines in sections
        if any(word in heading.lower() for word in RECOVERY_HEADING_WORDS)
    ]
    notes: list[str] = []
    for _heading, lines in relevant:
        paragraph: list[str] = []
        for line in [*lines, ""]:
            stripped = line.strip()
            if not stripped:
                if paragraph:
                    notes.append(" ".join(paragraph))
                    paragraph = []
            elif stripped.startswith("- "):
                if paragraph:
                    notes.append(" ".join(paragraph))
                    paragraph = []
                notes.append(stripped[2:].strip())
            else:
                paragraph.append(stripped)
    return {
        "sections": [heading for heading, _lines in relevant],
        "notes": notes,
        "fallback_mentioned": any(
            "fallback" in heading.lower() or "fall back" in " ".join(notes).lower()
            for heading, _lines in relevant
        ),
        "reset_reapply_mentioned": any(
            word in " ".join(notes).lower() for word in ("reapply", "reset", "re-appl")
        ),
    }


def _edit_from_request(request: dict, *, preset: str | None = None) -> ComponentEdit:
    return ComponentEdit(
        op="component",
        component=request["component"],
        instance=request.get("instance"),
        preset=preset or request.get("preset"),
        selection=request.get("selection") or {},
        inputs=request.get("inputs") or {},
        params=request.get("params") or {},
        tokens=request.get("tokens") or {},
        speech_seconds=request.get("speech_seconds") or (),
    )


def _operation_kinds(operations: list) -> dict[str, int]:
    counts: dict[str, int] = {}
    for operation in operations:
        if isinstance(operation, dict):
            name = str(operation.get("op", "unknown"))
        else:
            name = type(operation).__name__
        counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


def _clip_index(project: Project) -> dict[tuple[str, str], dict]:
    rows = {}
    for sequence in project.sequences:
        for track in sequence.tracks:
            for clip in track.clips:
                rows[(sequence.id, clip.id)] = {
                    "track": track.id,
                    "asset": clip.asset,
                    "span": clip.span.model_dump(mode="json"),
                    "source_in": str(clip.source_in),
                    "picture": clip.picture.model_dump(mode="json"),
                }
    return rows


def _project_diff(base: Project, result: Project) -> dict[str, int]:
    base_assets = {asset.id for asset in base.assets}
    result_assets = {asset.id for asset in result.assets}
    base_tracks = {
        (sequence.id, track.id)
        for sequence in base.sequences
        for track in sequence.tracks
    }
    result_tracks = {
        (sequence.id, track.id)
        for sequence in result.sequences
        for track in sequence.tracks
    }
    base_clips = _clip_index(base)
    result_clips = _clip_index(result)
    base_cues = sum(len(sequence.cues) for sequence in base.sequences)
    result_cues = sum(len(sequence.cues) for sequence in result.sequences)
    changed_clips = sum(
        1
        for key in base_clips.keys() & result_clips.keys()
        if base_clips[key] != result_clips[key]
    )
    return {
        "assets_added": len(result_assets - base_assets),
        "tracks_added": len(result_tracks - base_tracks),
        "clips_added": len(result_clips.keys() - base_clips.keys()),
        "clips_removed": len(base_clips.keys() - result_clips.keys()),
        "clips_changed": changed_clips,
        "cues_added": max(0, result_cues - base_cues),
        "assets_removed": len(base_assets - result_assets),
    }


def _commit_round_trip(
    fixture: Path,
    root: Path,
    base: Project,
    edit: ComponentEdit,
    slug: str,
) -> dict[str, Any]:
    path = fixture / f"evidence-{slug}.osc.json"
    if path.exists():
        path.unlink()
    store = Store(path)
    store.create(base)
    try:
        project, report = store.commit_component(edit)
    except Exception as exc:  # pragma: no cover - recorded as evidence
        return {
            "ok": False,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "path": path.relative_to(root).as_posix(),
        }
    reloaded = store.load()
    instance_id = report.get("instance", {}).get("id")
    persisted = any(
        instance.id == instance_id and instance.component == edit.component
        for instance in reloaded.components
    )
    overrides = inspect_instances(reloaded, instance=instance_id)["overrides"]
    ok = bool(
        report.get("changed")
        and reloaded.revision == base.revision + 1
        and persisted
        and not overrides
        and project.revision == reloaded.revision
    )
    return {
        "ok": ok,
        "status": "committed" if ok else "failed",
        "revision_before": base.revision,
        "revision_after": reloaded.revision,
        "instance_persisted": persisted,
        "overrides": len(overrides),
        "path": path.relative_to(root).as_posix(),
    }


def _plan_evidence(
    base: Project,
    plan,
    expected: dict | None = None,
) -> dict[str, Any]:
    metadata = plan.instance.metadata if plan.instance is not None else {}
    changed = plan.project != base
    operations = _operation_kinds(plan.report.get("operations", []))
    owned_paths = [field.path for field in plan.instance.fields] if plan.instance else []
    mismatches: dict[str, dict[str, Any]] = {}
    for key, value in (expected or {}).items():
        actual = metadata.get(key)
        if actual != value:
            mismatches[key] = {"expected": value, "actual": actual}
    hints = plan.report.get("hints", [])
    return {
        "changed": changed,
        "expected_checked": len(expected or {}),
        "expected_mismatches": mismatches,
        "fallback": bool(metadata.get("fallback")),
        "hint_kinds": sorted({str(hint.get("kind")) for hint in hints}),
        "hints": [
            {"kind": hint.get("kind"), "reason": hint.get("reason")}
            for hint in hints
            if hint.get("kind") == "fallback"
        ],
        "metadata_keys": sorted(metadata.keys()),
        "owned_fields": {"count": len(owned_paths), "sample": owned_paths[:8]},
        "operations": operations,
        "operation_count": len(plan.report.get("operations", [])),
        "timeline_diff": _project_diff(base, plan.project),
    }


def _package_corpus() -> list[tuple[Path, str]]:
    corpus = []
    suffixes = {".md", ".toml", ".json", ".py"}
    for path in sorted(BUNDLED_PACKAGES.rglob("*")):
        if path.is_file() and path.suffix in suffixes:
            try:
                corpus.append((path, path.read_text(encoding="utf8")))
            except UnicodeDecodeError:
                continue
    return corpus


def _workflow_texts() -> dict[str, str]:
    texts = {}
    for relative in WORKFLOW_SOURCES:
        path = REPO_ROOT / relative
        if path.is_file():
            texts[relative] = path.read_text(encoding="utf8")
    return texts


def _frequency_counts(
    registry: Registry,
    corpus: list[tuple[Path, str]],
    workflow_texts: dict[str, str],
) -> dict[str, dict[str, int]]:
    counts = {}
    for manifest in registry.manifests():
        entry = registry.entry(manifest.id)
        own = entry.directory.resolve()
        cross = 0
        for path, text in corpus:
            if own in path.resolve().parents or path.resolve() == own:
                continue
            cross += text.count(manifest.id)
        workflow = sum(text.count(manifest.id) for text in workflow_texts.values())
        counts[manifest.id] = {
            "examples": len(registry.examples(manifest.id)),
            "presets": len(manifest.presets),
            "cross_package_mentions": cross,
            "workflow_mentions": workflow,
        }
    return counts


def _rank(
    components: dict[str, dict],
    key: str,
    tie_key: str | None = None,
) -> list[dict[str, Any]]:
    ordered = sorted(
        components.values(),
        key=lambda item: (
            -float(item["metrics"][key]["score"]),
            -float(item["metrics"][tie_key]["score"]) if tie_key else 0.0,
            item["id"],
        ),
    )
    rows = []
    for index, item in enumerate(ordered, start=1):
        metrics = item["metrics"][key]
        row = {
            "rank": index,
            "component": item["id"],
            "score": metrics["score"],
        }
        row.update(
            {
                name: value
                for name, value in metrics.items()
                if name not in ("score", "formula")
            }
        )
        rows.append(row)
    return rows


def run_catalog_evidence(root: Path | str, *, quick: bool = False) -> dict[str, Any]:
    """Run schema, synthetic-fixture, recipe and ranking evidence."""
    root = Path(root)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    fixture = root / "fixture"
    fixture_info = generate_fixture(fixture)
    registry = Registry(fixture)
    manifests = sorted(registry.manifests(), key=lambda manifest: manifest.id)
    corpus = _package_corpus()
    workflow_texts = _workflow_texts()
    frequency = _frequency_counts(registry, corpus, workflow_texts)
    components: dict[str, dict] = {}
    failure_modes: list[dict[str, Any]] = []
    fallback_hints: list[dict[str, Any]] = []
    schema_errors: list[dict[str, Any]] = []

    for manifest in manifests:
        component_id = manifest.id
        entry = registry.entry(component_id)
        example_payloads: dict[str, dict] = {}
        schema: dict[str, Any] = {
            "status": "valid",
            "errors": [],
            "manifest_source": entry.source,
            "skill_header": False,
            "params_properties": [],
            "presets": [],
            "examples": [],
        }
        errors: list[str] = []
        if not manifest.title or not manifest.summary or not manifest.intents:
            errors.append("manifest missing title, summary or intents")
        if not manifest.presets:
            errors.append("manifest has no presets")
        skill = registry.skill(component_id)
        if not skill.startswith(f"# {component_id}"):
            errors.append("SKILL.md missing component heading")
        else:
            schema["skill_header"] = True
        try:
            params_class = registry.load_params_class(component_id)
            params_schema = params_class.model_json_schema()
            properties = params_schema.get("properties", {})
            if not properties:
                errors.append("params schema has no properties")
            schema["params_properties"] = sorted(properties.keys())
            for preset in manifest.presets:
                raw = registry.raw_preset_data(component_id, preset)
                preset_ok = True
                preset_error = None
                try:
                    if raw.get("version") != 1:
                        raise ValueError("preset version must be 1")
                    if not raw.get("description"):
                        raise ValueError("preset description is empty")
                    params_class.model_validate(raw.get("params", {}))
                except Exception as exc:
                    preset_ok = False
                    preset_error = f"{type(exc).__name__}: {exc}"
                    errors.append(f"preset {preset}: {preset_error}")
                schema["presets"].append(
                    {
                        "name": preset,
                        "valid": preset_ok,
                        "error": preset_error,
                        "has_units": isinstance(raw.get("units"), dict),
                        "has_use_conditions": bool(raw.get("use_conditions")),
                        "has_fallback": isinstance(raw.get("fallback"), dict),
                        "has_change_summary": isinstance(raw.get("change_summary"), dict),
                    }
                )
        except Exception as exc:
            errors.append(f"params module: {type(exc).__name__}: {exc}")
            params_class = None
        try:
            example_payloads = registry.examples(component_id)
            if not example_payloads:
                errors.append("component has no examples")
            for example_name, payload in example_payloads.items():
                example_ok = True
                example_error = None
                try:
                    if not payload.get("description"):
                        raise ValueError("example description is empty")
                    request = payload.get("request", {})
                    if request.get("component") != component_id:
                        raise ValueError("example request component mismatch")
                    if request.get("preset") not in manifest.presets:
                        raise ValueError(f"unknown example preset {request.get('preset')}")
                    if not payload.get("expected"):
                        raise ValueError("example expected metadata is empty")
                    Project.model_validate(payload["project"])
                except Exception as exc:
                    example_ok = False
                    example_error = f"{type(exc).__name__}: {exc}"
                    errors.append(f"example {example_name}: {example_error}")
                schema["examples"].append(
                    {
                        "name": example_name,
                        "valid": example_ok,
                        "error": example_error,
                        "preset": payload.get("request", {}).get("preset"),
                    }
                )
        except Exception as exc:
            errors.append(f"examples: {type(exc).__name__}: {exc}")
        if errors:
            schema["status"] = "invalid"
            schema["errors"] = errors
            schema_errors.append({"component": component_id, "errors": errors})

        recovery = recovery_path(skill)
        if not recovery["notes"]:
            schema_errors.append(
                {"component": component_id, "errors": ["recovery path extracted empty"]}
            )
        example_results: list[dict[str, Any]] = []
        for example_name, payload in example_payloads.items():
            request = payload.get("request", {})
            base = Project.model_validate(payload["project"])
            edit = _edit_from_request(request)
            try:
                plan = plan_component(base, fixture, edit, registry)
                evidence = _plan_evidence(base, plan, payload.get("expected"))
                evidence["name"] = example_name
                evidence["preset"] = request.get("preset")
                evidence["ok"] = True
                evidence["error"] = None
                slug = f"{component_id}-{example_name}".replace(".", "-")
                evidence["commit"] = _commit_round_trip(
                    fixture, root, base, edit, slug
                )
                if not evidence["commit"]["ok"]:
                    failure_modes.append(
                        {
                            "kind": "example_commit_failed",
                            "component": component_id,
                            "example": example_name,
                            "error": evidence["commit"].get("error")
                            or "commit round trip failed",
                        }
                    )
                for hint in evidence["hints"]:
                    fallback_hints.append(
                        {
                            "component": component_id,
                            "example": example_name,
                            "preset": request.get("preset"),
                            "reason": hint["reason"],
                        }
                    )
                if not evidence["changed"]:
                    failure_modes.append(
                        {
                            "kind": "example_no_change",
                            "component": component_id,
                            "example": example_name,
                            "error": "plan produced no project change",
                        }
                    )
            except Exception as exc:
                evidence = {
                    "name": example_name,
                    "preset": request.get("preset"),
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "commit": None,
                }
                failure_modes.append(
                    {
                        "kind": "example_plan_failed",
                        "component": component_id,
                        "example": example_name,
                        "error": evidence["error"],
                    }
                )
            example_results.append(evidence)

        direct_examples = {
            item["request"].get("preset"): name
            for name, item in sorted(example_payloads.items())
            if item["request"].get("preset")
        }
        template_name = next(iter(example_payloads), None)
        recipe_results: list[dict[str, Any]] = []
        for preset in manifest.presets:
            if preset in direct_examples:
                example_name = direct_examples[preset]
                template_override = False
            else:
                example_name = template_name
                template_override = True
            recipe: dict[str, Any] = {
                "component": component_id,
                "preset": preset,
                "ok": False,
                "error": None,
                "example": {
                    "package_example": example_name,
                    "direct": not template_override,
                    "template_override": template_override,
                },
                "recovery_path": recovery,
                "editable_output": {
                    "status": "failed",
                    "changed": False,
                    "owned_fields": 0,
                    "operations": {},
                },
            }
            if example_name is None:
                recipe["error"] = "component has no example to exercise recipe"
                failure_modes.append(
                    {
                        "kind": "recipe_no_example",
                        "component": component_id,
                        "preset": preset,
                        "error": recipe["error"],
                    }
                )
                recipe_results.append(recipe)
                continue
            payload = example_payloads[example_name]
            request = payload["request"]
            base = Project.model_validate(payload["project"])
            edit = _edit_from_request(request, preset=preset)
            try:
                plan = plan_component(base, fixture, edit, registry)
                evidence = _plan_evidence(base, plan, payload.get("expected") if not template_override else None)
                owned_count = evidence["owned_fields"]["count"]
                operations = evidence["operations"]
                editable_ok = bool(evidence["changed"] and (owned_count > 0 or operations))
                editable: dict[str, Any] = {
                    "status": "planned" if editable_ok else "failed",
                    "changed": evidence["changed"],
                    "owned_fields": owned_count,
                    "owned_field_sample": evidence["owned_fields"]["sample"],
                    "operations": operations,
                    "timeline_diff": evidence["timeline_diff"],
                }
                if quick:
                    editable["commit"] = {"status": "skipped_quick", "ok": None}
                else:
                    slug = f"recipe-{component_id}-{preset}".replace(".", "-")
                    commit = _commit_round_trip(fixture, root, base, edit, slug)
                    editable["commit"] = commit
                    if not commit["ok"]:
                        editable["status"] = "failed"
                recipe["ok"] = editable_ok
                recipe["fallback"] = evidence["fallback"]
                recipe["editable_output"] = editable
                if not editable_ok:
                    failure_modes.append(
                        {
                            "kind": "recipe_no_editable_output",
                            "component": component_id,
                            "preset": preset,
                            "example": example_name,
                            "error": "recipe produced no editable change",
                        }
                    )
                if not quick and editable["commit"].get("status") == "failed":
                    failure_modes.append(
                        {
                            "kind": "recipe_commit_failed",
                            "component": component_id,
                            "preset": preset,
                            "example": example_name,
                            "error": editable["commit"].get("error")
                            or "commit round trip failed",
                        }
                    )
                if evidence["expected_mismatches"]:
                    failure_modes.append(
                        {
                            "kind": "recipe_expected_mismatch",
                            "component": component_id,
                            "preset": preset,
                            "error": json.dumps(evidence["expected_mismatches"], sort_keys=True),
                        }
                    )
            except Exception as exc:
                recipe["error"] = f"{type(exc).__name__}: {exc}"
                recipe["editable_output"]["error"] = recipe["error"]
                failure_modes.append(
                    {
                        "kind": "recipe_plan_failed",
                        "component": component_id,
                        "preset": preset,
                        "example": example_name,
                        "template_override": template_override,
                        "error": recipe["error"],
                    }
                )
            recipe_results.append(recipe)

        example_owned = [
            item["owned_fields"]["count"] for item in example_results if item.get("ok")
        ]
        example_ops = [
            item["operation_count"] for item in example_results if item.get("ok")
        ]
        example_assets = [
            item["timeline_diff"]["assets_added"]
            for item in example_results
            if item.get("ok")
        ]
        mean_owned = round(sum(example_owned) / len(example_owned), 2) if example_owned else 0.0
        mean_ops = round(sum(example_ops) / len(example_ops), 2) if example_ops else 0.0
        mean_assets = (
            round(sum(example_assets) / len(example_assets), 2) if example_assets else 0.0
        )
        raw_frequency = frequency[component_id]
        frequency_score = (
            3 * raw_frequency["examples"]
            + 2 * raw_frequency["presets"]
            + raw_frequency["cross_package_mentions"]
            + raw_frequency["workflow_mentions"]
        )
        params_count = len(schema["params_properties"])
        correction_score = round(
            params_count + mean_owned + mean_ops + 2 * mean_assets, 2
        )
        committed_examples = sum(
            1
            for item in example_results
            if item.get("ok") and (item.get("commit") or {}).get("ok")
        )
        recipes_complete = sum(
            1
            for recipe in recipe_results
            if recipe["ok"]
            and recipe["editable_output"]["status"] in ("committed", "planned")
        )
        components[component_id] = {
            "id": component_id,
            "family": component_id.split(".", 1)[0],
            "title": manifest.title,
            "version": manifest.version,
            "manifest": {
                "outputs": list(manifest.outputs),
                "providers": list(manifest.providers),
                "presets": list(manifest.presets),
                "intents": list(manifest.intents),
                "selection": list(manifest.selection),
                "cost": manifest.cost,
            },
            "schema_evidence": schema,
            "synthetic_media_evidence": {
                "status": "exercised" if example_results else "not_exercised",
                "behavior_not_real_footage": True,
                "examples": example_results,
                "recipes": recipe_results,
                "summary": {
                    "examples": len(example_results),
                    "examples_planned": sum(1 for item in example_results if item.get("ok")),
                    "examples_committed": committed_examples,
                    "recipes": len(recipe_results),
                    "recipes_complete": recipes_complete,
                    "recipes_failed": len(recipe_results) - recipes_complete,
                },
            },
            "real_media_evidence": {
                "status": "uncollected",
                "reason": (
                    "No real-footage comparison was collected; the shared fixture is "
                    "generated synthetic media and cannot establish real-media behavior."
                ),
            },
            "editorial_preference_evidence": {
                "status": "uncollected",
                "reason": (
                    "No human editor ratings or preference votes were collected for this "
                    "component or its presets."
                ),
            },
            "recovery_path": recovery,
            "editable_output": {
                "examples_with_owned_fields": sum(
                    1
                    for item in example_results
                    if item.get("ok") and item["owned_fields"]["count"] > 0
                ),
                "examples_with_operations": sum(
                    1
                    for item in example_results
                    if item.get("ok") and item["operation_count"] > 0
                ),
                "examples_committed_round_trip": committed_examples,
                "mean_owned_fields": mean_owned,
                "max_owned_fields": max(example_owned, default=0),
                "mean_operations": mean_ops,
                "mean_generated_assets": mean_assets,
            },
            "metrics": {
                "frequency_proxy": {
                    **raw_frequency,
                    "score": frequency_score,
                    "formula": (
                        "3*examples + 2*presets + cross_package_mentions + workflow_mentions"
                    ),
                },
                "correction_cost_proxy": {
                    "params": params_count,
                    "mean_owned_fields": mean_owned,
                    "mean_operations": mean_ops,
                    "mean_generated_assets": mean_assets,
                    "score": correction_score,
                    "formula": (
                        "params + mean_owned_fields + mean_operations + "
                        "2*mean_generated_assets"
                    ),
                },
            },
        }
        freq = components[component_id]["metrics"]["frequency_proxy"]["score"]
        components[component_id]["metrics"]["priority_score"] = round(
            float(freq) * float(correction_score), 2
        )
        components[component_id]["metrics"]["priority_formula"] = (
            "frequency_proxy.score * correction_cost_proxy.score"
        )

    # Add per-component ranks after all scores exist.
    by_frequency = _rank(components, "frequency_proxy")
    by_correction = _rank(components, "correction_cost_proxy")
    frequency_rank = {row["component"]: row["rank"] for row in by_frequency}
    correction_rank = {row["component"]: row["rank"] for row in by_correction}
    priority_rows = sorted(
        components.values(),
        key=lambda item: (
            -float(item["metrics"]["priority_score"]),
            -float(item["metrics"]["frequency_proxy"]["score"]),
            item["id"],
        ),
    )
    by_priority = []
    for index, item in enumerate(priority_rows, start=1):
        by_priority.append(
            {
                "rank": index,
                "component": item["id"],
                "score": item["metrics"]["priority_score"],
                "frequency_score": item["metrics"]["frequency_proxy"]["score"],
                "correction_cost_score": item["metrics"]["correction_cost_proxy"]["score"],
            }
        )
    for component_id, item in components.items():
        item["ranks"] = {
            "frequency": frequency_rank[component_id],
            "correction_cost": correction_rank[component_id],
            "priority": next(
                row["rank"] for row in by_priority if row["component"] == component_id
            ),
        }

    all_examples = [
        item
        for component in components.values()
        for item in component["synthetic_media_evidence"]["examples"]
    ]
    all_recipes = [
        item
        for component in components.values()
        for item in component["synthetic_media_evidence"]["recipes"]
    ]
    recipes_with_notes = sum(
        1 for recipe in all_recipes if recipe["recovery_path"]["notes"]
    )
    recipes_with_example = sum(
        1 for recipe in all_recipes if recipe["example"]["package_example"]
    )
    direct_recipes = sum(1 for recipe in all_recipes if recipe["example"]["direct"])
    recipes_complete = sum(
        1
        for recipe in all_recipes
        if recipe["ok"]
        and recipe["editable_output"]["status"] in ("committed", "planned")
    )
    summary = {
        "format": EVIDENCE_FORMAT,
        "label": "synthetic",
        "quick": quick,
        "root": str(root),
        "fixture": fixture_info,
        "component_count": len(components),
        "preset_count": sum(
            len(item["manifest"]["presets"]) for item in components.values()
        ),
        "example_count": len(all_examples),
        "recipe_count": len(all_recipes),
        "evidence_status": {
            "schema_validity": {
                "valid_components": sum(
                    1
                    for item in components.values()
                    if item["schema_evidence"]["status"] == "valid"
                ),
                "invalid_components": len(schema_errors),
                "presets_checked": sum(
                    len(item["schema_evidence"]["presets"])
                    for item in components.values()
                ),
                "examples_checked": len(all_examples),
            },
            "synthetic_media_behavior": {
                "status": "exercised",
                "label": "synthetic",
                "real_footage": False,
                "examples_planned": sum(1 for item in all_examples if item.get("ok")),
                "examples_committed": sum(
                    1
                    for item in all_examples
                    if item.get("ok") and (item.get("commit") or {}).get("ok")
                ),
                "expected_matches": sum(
                    1
                    for item in all_examples
                    if item.get("ok") and not item["expected_mismatches"]
                ),
                "note": (
                    "Plan/commit results on one generated synthetic fixture; not evidence "
                    "of real-footage behavior or visual/audio quality."
                ),
            },
            "real_media": {
                "status": "uncollected",
                "reason": (
                    "No real-media fixtures or comparisons were available; only generated "
                    "synthetic media was exercised."
                ),
            },
            "editorial_preference": {
                "status": "uncollected",
                "reason": (
                    "No human editorial preference votes or ratings were collected; "
                    "frequency and correction-cost figures are deterministic proxies."
                ),
            },
        },
        "coverage": {
            "components_with_examples": sum(
                1 for item in components.values() if item["schema_evidence"]["examples"]
            ),
            "components_with_recovery_path": sum(
                1 for item in components.values() if item["recovery_path"]["notes"]
            ),
            "components_with_editable_output": sum(
                1
                for item in components.values()
                if item["editable_output"]["examples_committed_round_trip"] > 0
                or item["editable_output"]["examples_with_operations"] > 0
            ),
            "recipes_total": len(all_recipes),
            "recipes_with_example": recipes_with_example,
            "recipes_with_direct_example": direct_recipes,
            "recipes_without_direct_example": len(all_recipes) - direct_recipes,
            "recipes_with_recovery_path": recipes_with_notes,
            "recipes_complete": recipes_complete,
            "recipes_failed": len(all_recipes) - recipes_complete,
        },
        "failure_modes": sorted(
            failure_modes,
            key=lambda item: (
                item.get("kind", ""),
                item.get("component", ""),
                item.get("preset", ""),
                item.get("example", ""),
            ),
        ),
        "schema_errors": schema_errors,
        "fallback_hint_observations": sorted(
            fallback_hints,
            key=lambda item: (item["component"], item["example"]),
        ),
        "rankings": {
            "formulas": {
                "frequency_proxy": (
                    "3*examples + 2*presets + cross_package_mentions + workflow_mentions"
                ),
                "workflow_sources": list(WORKFLOW_SOURCES),
                "correction_cost_proxy": (
                    "params + mean_owned_fields + mean_operations + "
                    "2*mean_generated_assets"
                ),
                "priority_score": (
                    "frequency_proxy.score * correction_cost_proxy.score"
                ),
            },
            "by_frequency": by_frequency,
            "by_correction_cost": by_correction,
            "by_priority": by_priority,
        },
        "limitations": [
            "Synthetic fixture media cannot establish real-footage behavior or aesthetic quality.",
            "Editorial preference remains uncollected; no human votes were held.",
            "Frequency-of-use and correction-cost figures are deterministic proxies built from bundled examples, presets, cross-package mentions, workflow mentions and editable-surface counts, not telemetry.",
            f"{len(all_recipes) - direct_recipes} presets reuse a component example template "
            "with the preset override because they have no dedicated package example; direct "
            "example coverage is reported separately.",
            "Generated font fallback hints depend on installed system fonts.",
        ],
        "components": [components[key] for key in sorted(components)],
    }
    _write_json(root / "catalog_evidence.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="Output folder for evidence")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Skip per-recipe store commits while keeping schema, example and plan checks",
    )
    args = parser.parse_args(argv)
    summary = run_catalog_evidence(args.folder, quick=args.quick)
    print(
        json.dumps(
            {
                "format": summary["format"],
                "quick": summary["quick"],
                "components": summary["component_count"],
                "presets": summary["preset_count"],
                "examples": summary["example_count"],
                "recipes": summary["recipe_count"],
                "evidence_status": summary["evidence_status"],
                "coverage": summary["coverage"],
                "failure_modes": len(summary["failure_modes"]),
                "fallback_hints": len(summary["fallback_hint_observations"]),
                "top_frequency": summary["rankings"]["by_frequency"][:3],
                "top_correction_cost": summary["rankings"]["by_correction_cost"][:3],
                "top_priority": summary["rankings"]["by_priority"][:3],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
