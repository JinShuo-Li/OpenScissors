"""Project-bound stdio bridge. No shell, script evaluation or network listener."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from typing import Any, Literal
from uuid import uuid4

from mcp.server.fastmcp import FastMCP

from . import delivery, interchange, packaging, player, workers
from .analysis import analyze_asset as run_analysis
from .brands import describe_brand, list_brands
from .components import (
    get_component,
    inspect_instances,
    list_components,
    plan_component,
    source_handles,
)
from .edit import Batch, ComponentEdit, Register, UpdateAsset, apply
from .inspection import View
from .inspection import inspect as review
from .library import catalog
from .media import probe
from .media import render as export
from .multicam import Multicam, sync
from .observations import query_observations, timeline_observations
from .providers import available_providers
from .skills import get_skill, list_skills
from .store import ConflictError, Store
from .timing import FrameRange
from .tracking import track_region


def _schema(operation):
    schema = Batch.json_schema()
    if not operation:
        return sorted(schema["items"]["discriminator"]["mapping"])
    ref = schema["items"]["discriminator"]["mapping"].get(operation)
    if not ref:
        raise ValueError("Unknown operation")
    defs = {}

    def visit(node):
        if isinstance(node, dict):
            if "$ref" in node:
                key = node["$ref"].split("/")[-1]
                if key not in defs:
                    defs[key] = schema["$defs"][key]
                    visit(defs[key])
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit({"$ref": ref})
    return {"$ref": ref, "$defs": defs}


def serve(store: Store):
    app = FastMCP("OpenScissors")
    root = store.path.parent
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openscissors")
    tasks = {}
    guard = Lock()

    def local(name):
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Expected a path inside the project directory")
        return path

    def scoped(candidate):
        for asset in candidate.assets:
            if asset.path:
                local(asset.path)
            if asset.card:
                for line in asset.card.lines:
                    if line.font_file:
                        local(line.font_file)
        for seq in candidate.sequences:
            for style in seq.styles:
                if style.font_file:
                    local(style.font_file)
            for track in seq.tracks:
                for clip in track.clips:
                    if lut := clip.picture.grade.lut:
                        local(lut)

    @app.tool()
    def discover(
        operation: str | None = None,
        component: str | None = None,
        include: list[str] | None = None,
        intent: str | None = None,
        skill: str | None = None,
        brand: str | None = None,
    ) -> dict[str, Any]:
        """List edit operations, components and editorial Skills, or fetch one operation schema, component detail (schema, presets, examples, Skill and cost on demand), workflow Skill body or brand pack."""
        base = {
            "operations": _schema(operation),
            "time": "Half-open sequence frames, rational source seconds",
            "review": ["plan", "peek", "sheet", "scopes", "listen", "measure"],
            "observations": ["word", "speech", "beat", "shot"],
            "analysis": ["speech", "beats", "onsets", "shots", "words", "speakers"],
            "providers": available_providers(),
            "search": ["index", "image", "text"],
            "skills": list_skills(),
            "brands": list_brands(root),
            "interchange": {
                "formats": interchange.FORMAT_VERSION,
                "loss_report": interchange.LOSS_REPORT_FORMAT,
            },
            "delivery": {
                "format": delivery.DELIVERY_FORMAT,
                "archives": sorted(delivery.ARCHIVE_FORMATS),
            },
            "workers": {
                "protocol": workers.PROTOCOL_VERSION,
                "job": workers.JOB_FORMAT,
                "worker": workers.WORKER_FORMAT,
                "adapter": workers.ADAPTER_CONTRACT,
            },
            "player": {
                "format": player.PLAYER_FORMAT,
                "version": player.PLAYER_VERSION,
                "manifest": player.MANIFEST_FORMAT,
            },
            "release": {
                "format": packaging.RELEASE_FORMAT,
                "archives": sorted(packaging.ARCHIVE_FORMATS),
            },
        }
        if component:
            detail = get_component(component, root, include)
            result = {**base, **detail, "component": detail}
            if skill:
                result["workflow_skill"] = get_skill(skill)
            if brand:
                result["brand_pack"] = describe_brand(brand, root)
            return result
        if skill:
            return {**base, "skill": get_skill(skill)}
        if brand:
            return {**base, "brand": describe_brand(brand, root)}
        return {**base, "components": list_components(root, intent=intent)}

    @app.tool()
    def query(
        kind: Literal[
            "project",
            "catalog",
            "sequence",
            "probe",
            "sync",
            "track",
            "multicam",
            "branches",
            "observations",
            "analysis",
            "components",
            "instances",
            "handles",
            "search",
        ] = "project",
        sequence: str = "main",
        search: str = "",
        options: dict | None = None,
    ) -> dict[str, Any]:
        """Read a snapshot or propose edits. Probe accepts asset_id/path. Track accepts track/clip_id/box with optional start/end/step/weighting/scale/resume_at anchors. Sync accepts master/angles/by. Multicam accepts a switch list. Observations filter or map source times; analysis detects local speech, beats, onsets or shots and returns operations. Components lists packages by search/intent; instances lists generated instances with manual overrides; handles reports source handle availability per clip."""
        project = store.load()
        opts = options or {}
        if kind == "branches":
            name = opts.get("name")
            if name:
                data = {"branch": store.branch(name).model_dump(mode="json")}
            else:
                data = {
                    "branches": [
                        {"name": key, "revision": value.revision}
                        for key, value in sorted(store.branches().items())
                    ]
                }
        elif kind == "catalog":
            data = catalog(project, root, search)
        elif kind == "sequence":
            seq = project.sequence(sequence)
            data = {"sequence": seq.model_dump(mode="json"), "orphans": seq.orphans}
        elif kind == "probe":
            op = Register(asset=probe(opts["asset_id"], local(opts["path"])))
            data = {"operations": [op.model_dump(mode="json")]}
        elif kind == "sync":
            data = sync(project, root, **opts)
        elif kind == "track":
            data = track_region(project, root, sequence, **opts)
        elif kind == "multicam":
            ops = Multicam(sequence=sequence, **opts).edits(project)
            data = {"operations": [op.model_dump(mode="json") for op in ops]}
        elif kind == "observations":
            if opts.get("timeline"):
                window = (
                    FrameRange.model_validate(opts["window"]) if opts.get("window") else None
                )
                data = timeline_observations(
                    project,
                    sequence=sequence,
                    window=window,
                    asset=opts.get("asset"),
                    kind=opts.get("kind"),
                    clip_id=opts.get("clip_id"),
                    include_stale=opts.get("include_stale", False),
                )
            else:
                data = query_observations(
                    project,
                    asset=opts.get("asset"),
                    kind=opts.get("kind"),
                    include_stale=opts.get("include_stale", False),
                )
        elif kind == "analysis":
            options = dict(opts)
            asset = options.pop("asset")
            analysis_kind = options.pop("kind")
            cache = options.pop("cache", True)
            data = run_analysis(
                project, root, asset, analysis_kind, cache=cache, **options
            )
        elif kind == "components":
            data = {
                "components": list_components(
                    root,
                    search=opts.get("search", search),
                    intent=opts.get("intent"),
                )
            }
        elif kind == "instances":
            data = inspect_instances(
                project,
                search=opts.get("search", search),
                instance=opts.get("instance"),
                component=opts.get("component"),
            )
        elif kind == "handles":
            data = source_handles(
                project,
                sequence=sequence,
                search=opts.get("search", search),
                clip_id=opts.get("clip_id"),
                asset_id=opts.get("asset_id"),
            )
        elif kind == "search":
            from .search import build_index, query_search

            action = opts.get("action", "query")
            if action == "index":
                data = build_index(
                    project,
                    root,
                    opts["asset_id"],
                    interval=opts.get("interval", "1/2"),
                    start=opts.get("start", 0),
                    end=opts.get("end"),
                    cache=opts.get("cache", True),
                    refresh=opts.get("refresh", False),
                )
            elif action == "query":
                image = opts.get("image")
                if image is not None:
                    if not isinstance(image, str):
                        raise ValueError("image must be a project-relative path string")
                    image = str(local(image).relative_to(root))
                data = query_search(
                    project,
                    root,
                    sequence=opts.get("sequence", sequence),
                    image=image,
                    text=opts.get("text"),
                    asset_id=opts.get("asset_id"),
                    interval=opts.get("interval", "1/2"),
                    threshold=opts.get("threshold", 0.6),
                    limit=opts.get("limit", 10),
                    context=opts.get("context", 1),
                    cache=opts.get("cache", True),
                )
            else:
                raise ValueError("Search action must be index or query")
        else:
            data = project.model_dump(mode="json")
        return {"revision": project.revision, **data}

    @app.tool()
    def edit(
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
    ) -> dict[str, Any]:
        """Apply a batch as one revision, undo/redo, manage a branch, or build/apply/update/reapply/reset/detach/delete a component instance atomically with optional dry_run and expected revision."""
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
            edit_obj = ComponentEdit.model_validate(payload)
            old = store.load()
            if expected_revision is not None and old.revision != expected_revision:
                raise ConflictError(
                    f"Expected revision {expected_revision}, found {old.revision}"
                )
            if dry_run:
                planned = plan_component(old, root, edit_obj)
                scoped(planned.project)
                return {
                    "revision": old.revision,
                    "dry_run": True,
                    "changed": planned.project != old,
                    **planned.report,
                }
            planned = plan_component(old, root, edit_obj)
            scoped(planned.project)
            project, report = store.commit_component(
                edit_obj, expected=expected_revision
            )
            return report
        if action in ("undo", "redo"):
            if operations or branch is not None:
                raise ValueError("History actions cannot include edits or branches")
            project = (store.undo if action == "undo" else store.redo)(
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
                    "revision": store.branch_delete(branch),
                }
            if action == "promote":
                if operations:
                    raise ValueError("Promote cannot include edits")
                project = store.promote(
                    branch, expected=expected_revision, remove=False
                )
                return {"branch": branch, "revision": project.revision}
            ops = Batch.validate_python(operations or [])
            old = store.branch(branch) if branch in store.branches() else store.load()
            for op in ops:
                if isinstance(op, (Register, UpdateAsset)):
                    if op.asset.path:
                        local(op.asset.path)
                    if op.asset.proxy:
                        local(op.asset.proxy)
            scoped(apply(old, *ops, root=root))
            if branch not in store.branches():
                store.create_branch(branch, expected=expected_revision)
            project = store.branch_commit(branch, *ops, expected=expected_revision)
            return {"branch": branch, "revision": project.revision}
        if branch is not None:
            raise ValueError("Use action='branch' to edit a branch")
        old = store.load()
        ops = Batch.validate_python(operations)
        for op in ops:
            if isinstance(op, (Register, UpdateAsset)):
                if op.asset.path:
                    local(op.asset.path)
                if op.asset.proxy:
                    local(op.asset.proxy)
        candidate = apply(old, *ops, root=root)
        scoped(candidate)
        project = store.commit(
            *ops, expected=old.revision if expected_revision is None else expected_revision
        )
        return {"revision": project.revision}

    @app.tool()
    def inspect(
        kind: View = "plan",
        output: str | None = None,
        sequence: str = "main",
        window: FrameRange | None = None,
        solo: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Resolve source reads or generate an optional PNG, WAV or loudness report."""
        return review(
            store.load(),
            root,
            kind,
            local(output) if output else None,
            sequence,
            window,
            solo,
            overwrite=overwrite,
        )

    @app.tool()
    def render(
        output: str,
        sequence: str = "main",
        window: FrameRange | None = None,
        preview: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Queue an MP4 from the current immutable revision. Poll jobs for completion."""
        project = store.load()
        destination = local(output)
        job = uuid4().hex
        stop = Event()
        progress = {"phase": "queued", "rendered": 0, "total": None}

        def noticed(info):
            progress.update(info)

        def run():
            stats = {}
            result = export(
                project,
                sequence,
                destination,
                root=root,
                window=window,
                preview=preview,
                stats=stats,
                cancelled=stop,
                overwrite=overwrite,
                progress=noticed,
            )
            return {"output": str(destination), "frames": result.window.length, "cache": stats}

        with guard:
            tasks[job] = (pool.submit(run), stop, project.revision, progress)
        return {"id": job, "revision": project.revision}

    @app.tool()
    def jobs(job_id: str | None = None, cancel: bool = False) -> dict[str, Any]:
        """List session jobs or request cancellation by ID."""
        if cancel and not job_id:
            raise ValueError("Cancellation requires a job ID")
        with guard:
            selected = {job_id: tasks[job_id]} if job_id else tasks.copy()
        result = {}
        for key, (future, stop, revision, progress) in selected.items():
            if cancel:
                stop.set()
                future.cancel()
            entry = {"revision": revision, "progress": dict(progress)}
            if future.cancelled():
                entry["status"] = "cancelled"
            elif not future.done():
                entry["status"] = "running" if future.running() else "queued"
            elif error := future.exception():
                entry.update(
                    status="cancelled" if isinstance(error, InterruptedError) else "failed",
                    error=str(error),
                )
            else:
                entry.update(status="done", **future.result())
            result[key] = entry
        return result

    return app
