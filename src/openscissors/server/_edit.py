"""Handler for the MCP `edit` tool."""

from __future__ import annotations

import copy
import json
from typing import Any, Literal

from filelock import FileLock

from .._common import reject_json_constant
from ._context import (
    components,
    edit_ops,
    scene_patch,
    scene_schema,
    scoring_models,
)


def handle_edit(
    ctx,
    operations: list[dict] | None = None,
    expected_revision: int | None = None,
    action: Literal[
        "apply",
        "undo",
        "redo",
        "branch",
        "promote",
        "discard",
        "update",
        "reapply",
        "reset",
        "detach",
        "delete",
        "component",
        "scene_patch",
        "score_patch",
        "repair",
        "typography",
    ] = "apply",
    branch: str | None = None,
    component: str | None = None,
    component_action: Literal[
        "apply", "update", "reapply", "reset", "detach", "delete"
    ] | None = None,
    instance: str | None = None,
    preset: str | None = None,
    selection: dict | None = None,
    params: dict | None = None,
    tokens: dict | None = None,
    inputs: dict | None = None,
    reset: list[str] | None = None,
    speech_seconds: list | None = None,
    dry_run: bool = False,
    scene: str | None = None,
    patches: dict | None = None,
    score: str | None = None,
    target: Literal["score", "performance"] = "score",
    request: dict | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Apply a batch as one revision, undo/redo, manage a branch, build/apply/update/reapply/reset/detach/delete a component instance atomically, patch project-local scene JSON properties with action='scene_patch' (scene and patches), or patch score/performance JSON properties with action='score_patch' (score, patches, target), or run editorial repair/typography requests with action='repair' (request dict, or instance to remove; dry_run/expected/reset/force) or action='typography' (request dict with dry_run/expected/reset), with optional dry_run and expected revision."""
    if action in ("repair", "typography"):
        if operations or branch is not None:
            raise ValueError("Editorial edits cannot include project operations or branches")
        if any(
            value is not None
            for value in (
                component,
                component_action,
                preset,
                selection,
                params,
                tokens,
                inputs,
                speech_seconds,
                scene,
                patches,
                score,
            )
        ):
            raise ValueError("Editorial edits cannot include component, scene or score fields")
        if action == "repair":
            from ..repair import apply_repair, remove_repair

            if request is not None and instance is not None:
                raise ValueError("Repair edit accepts either request or instance, not both")
            if request is not None:
                if not isinstance(request, dict):
                    raise ValueError("Repair request must be a JSON object")
                result = apply_repair(
                    ctx.store,
                    request,
                    expected=expected_revision,
                    dry_run=dry_run,
                    reset=reset,
                )
            elif instance:
                if preset is not None:
                    raise ValueError("Repair removal does not accept preset")
                result = remove_repair(
                    ctx.store,
                    instance,
                    expected=expected_revision,
                    force=force,
                )
            else:
                raise ValueError("Repair edit requires a request object or instance")
            if not dry_run:
                ctx.scoped(ctx.store.load())
            return result
        from ..typography import apply_typography

        if not isinstance(request, dict):
            raise ValueError("Typography edit requires a request object")
        if instance is not None:
            raise ValueError("Typography edit selects its target inside request")
        result = apply_typography(
            ctx.store,
            request,
            expected=expected_revision,
            dry_run=dry_run,
            reset=reset,
        )
        if not dry_run:
            ctx.scoped(ctx.store.load())
        return result
    if action == "scene_patch":
        if operations or branch is not None:
            raise ValueError("Scene patches cannot include project operations or branches")
        if any(
            value is not None
            for value in (
                component,
                instance,
                preset,
                selection,
                params,
                tokens,
                inputs,
                reset,
                speech_seconds,
            )
        ) or component_action is not None:
            raise ValueError("Scene patches cannot include component edit fields")
        if not isinstance(scene, str) or not scene:
            raise ValueError("Scene patch requires a scene path")
        if not isinstance(patches, dict) or not patches:
            raise ValueError("Scene patch requires a non-empty patches object")
        target = ctx.local(scene)
        if not target.is_file():
            raise FileNotFoundError(f"Scene not found: {scene}")
        with FileLock(str(target) + ".lock", timeout=10):
            loaded = scene_schema.load_scene(target)
            patched = scene_patch.patch_scene_many(loaded, patches)
            if expected_revision is not None:
                current = ctx.store.load()
                if current.revision != expected_revision:
                    from ..store import ConflictError

                    raise ConflictError(
                        f"Expected revision {expected_revision}, found {current.revision}"
                    )
            changed = patched != loaded
            if changed and not dry_run:
                scene_schema.dump_scene(patched, target)
        result: dict[str, Any] = {
            "scene": target.relative_to(ctx.root).as_posix(),
            "paths": list(patches),
            "changed": changed,
            "revision": ctx.store.load().revision,
        }
        if dry_run:
            result["dry_run"] = True
        return result
    if action == "score_patch":
        if operations or branch is not None:
            raise ValueError("Score patches cannot include project operations or branches")
        if any(
            value is not None
            for value in (
                component,
                instance,
                preset,
                selection,
                params,
                tokens,
                inputs,
                reset,
                speech_seconds,
                scene,
            )
        ) or component_action is not None:
            raise ValueError("Score patches cannot include scene or component edit fields")
        if not isinstance(score, str) or not score:
            raise ValueError("Score patch requires a score path")
        if not isinstance(patches, dict) or not patches:
            raise ValueError("Score patch requires a non-empty patches object")
        if target not in ("score", "performance"):
            raise ValueError("Score patch target must be score or performance")
        target_path = ctx.local(score)
        if not target_path.is_file():
            raise FileNotFoundError(f"Score document not found: {score}")
        model = (
            scoring_models.Score
            if target == "score"
            else scoring_models.Performance
        )
        with FileLock(str(target_path) + ".lock", timeout=10):
            source_text = target_path.read_text(encoding="utf8")
            try:
                source_document = json.loads(
                    source_text, parse_constant=reject_json_constant
                )
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid {target} JSON in {score}: {exc}"
                ) from exc
            if not isinstance(source_document, dict):
                raise ValueError(f"{target} document must be a JSON object")
            original = model.model_validate(source_document)
            document = copy.deepcopy(source_document)
            for path, value in patches.items():
                if not isinstance(path, str) or not path:
                    raise ValueError("Score patch paths must be nonempty strings")
                ctx.patch_json_document(document, path, value)
            try:
                updated = model.model_validate(document)
            except Exception as exc:
                raise ValueError(f"Patched {target} is invalid: {exc}") from exc
            if expected_revision is not None:
                current = ctx.store.load()
                if current.revision != expected_revision:
                    from ..store import ConflictError

                    raise ConflictError(
                        f"Expected revision {expected_revision}, found {current.revision}"
                    )
            changed = updated != original
            if changed and not dry_run:
                temporary = target_path.with_suffix(target_path.suffix + ".tmp")
                temporary.write_text(
                    json.dumps(
                        updated.model_dump(mode="json"),
                        ensure_ascii=False,
                        sort_keys=True,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf8",
                )
                temporary.replace(target_path)
        result = {
            "document": target_path.relative_to(ctx.root).as_posix(),
            "target": target,
            "paths": list(patches),
            "changed": changed,
            "revision": ctx.store.load().revision,
        }
        if dry_run:
            result["dry_run"] = True
        return result
    component_actions = {"update", "reapply", "reset", "detach", "delete"}
    is_component = (
        component is not None
        or instance is not None
        or component_action is not None
        or action in component_actions
        or action == "component"
    )
    if is_component:
        if branch is not None:
            raise ValueError(
                "Component edits target the active project; do not pass a branch"
            )
        if operations:
            raise ValueError("Component edits cannot include batch operations")
        if action in ("undo", "redo", "branch", "promote", "discard"):
            raise ValueError(f"Action {action} cannot be combined with a component edit")
        chosen = component_action or (
            "apply" if action in ("apply", "component") else action
        )
        if chosen not in (
            "apply",
            "update",
            "reapply",
            "reset",
            "detach",
            "delete",
        ):
            raise ValueError(f"Unknown component action: {chosen}")
        payload: dict[str, Any] = {"op": "component", "action": chosen}
        if component is not None:
            payload["component"] = component
        if instance is not None:
            payload["instance"] = instance
        if preset is not None:
            payload["preset"] = preset
        if selection is not None:
            payload["selection"] = selection
        if params is not None:
            payload["params"] = params
        if tokens is not None:
            payload["tokens"] = tokens
        if inputs is not None:
            payload["inputs"] = inputs
        if reset is not None:
            payload["reset"] = reset
        if speech_seconds is not None:
            payload["speech_seconds"] = speech_seconds
        edit_obj = edit_ops.ComponentEdit.model_validate(payload)
        old = ctx.store.load()
        if expected_revision is not None and old.revision != expected_revision:
            from ..store import ConflictError

            raise ConflictError(
                f"Expected revision {expected_revision}, found {old.revision}"
            )
        if dry_run:
            planned = components.plan_component(old, ctx.root, edit_obj)
            ctx.scoped(planned.project)
            return {
                "revision": old.revision,
                "dry_run": True,
                "changed": planned.project != old,
                **planned.report,
            }
        planned = components.plan_component(old, ctx.root, edit_obj)
        ctx.scoped(planned.project)
        project, report = ctx.store.commit_component(
            edit_obj, expected=expected_revision
        )
        return report
    if action in ("undo", "redo"):
        if operations or branch is not None:
            raise ValueError("History actions cannot include edits or branches")
        project = (ctx.store.undo if action == "undo" else ctx.store.redo)(
            expected=expected_revision
        )
        return {"revision": project.revision}
    if action in ("branch", "promote", "discard"):
        if not branch:
            raise ValueError(f"Action {action} requires a branch name")
        if action == "discard":
            if operations:
                raise ValueError("Discard cannot include edits")
            return {
                "branch": branch,
                "revision": ctx.store.branch_delete(branch),
            }
        if action == "promote":
            if operations:
                raise ValueError("Promote cannot include edits")
            project = ctx.store.promote(
                branch, expected=expected_revision, remove=False
            )
            return {"branch": branch, "revision": project.revision}
        ops = edit_ops.Batch.validate_python(operations or [])
        old = ctx.store.branch(branch) if branch in ctx.store.branches() else ctx.store.load()
        for op in ops:
            if isinstance(op, (edit_ops.Register, edit_ops.UpdateAsset)):
                if op.asset.path:
                    ctx.local(op.asset.path)
                if op.asset.proxy:
                    ctx.local(op.asset.proxy)
        ctx.scoped(edit_ops.apply(old, *ops, root=ctx.root))
        if branch not in ctx.store.branches():
            ctx.store.create_branch(branch, expected=expected_revision)
        project = ctx.store.branch_commit(branch, *ops, expected=expected_revision)
        return {"branch": branch, "revision": project.revision}
    if branch is not None:
        raise ValueError("Use action='branch' to edit a branch")
    old = ctx.store.load()
    ops = edit_ops.Batch.validate_python(operations)
    for op in ops:
        if isinstance(op, (edit_ops.Register, edit_ops.UpdateAsset)):
            if op.asset.path:
                ctx.local(op.asset.path)
            if op.asset.proxy:
                ctx.local(op.asset.proxy)
    candidate = edit_ops.apply(old, *ops, root=ctx.root)
    ctx.scoped(candidate)
    project = ctx.store.commit(
        *ops, expected=old.revision if expected_revision is None else expected_revision
    )
    return {"revision": project.revision}
