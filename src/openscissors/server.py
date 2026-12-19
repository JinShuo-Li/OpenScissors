"""Project-bound stdio bridge. No shell, script evaluation or network listener."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from typing import Any, Literal
from uuid import uuid4

from mcp.server.fastmcp import FastMCP

from .analysis import analyze_asset as run_analysis
from .edit import Batch, Register, UpdateAsset, apply
from .inspection import View
from .inspection import inspect as review
from .library import catalog
from .media import probe
from .media import render as export
from .multicam import Multicam, sync
from .observations import query_observations, timeline_observations
from .store import Store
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
    def discover(operation: str | None = None) -> dict[str, Any]:
        """List edit operations or fetch the schema of one operation."""
        return {
            "operations": _schema(operation),
            "time": "Half-open sequence frames, rational source seconds",
            "review": ["plan", "peek", "sheet", "scopes", "listen", "measure"],
            "observations": ["word", "speech", "beat", "shot"],
            "analysis": ["speech", "beats", "onsets", "shots"],
        }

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
        ] = "project",
        sequence: str = "main",
        search: str = "",
        options: dict | None = None,
    ) -> dict[str, Any]:
        """Read a snapshot or propose edits. Probe accepts asset_id/path. Track accepts track/clip_id/box with optional start/end/step/weighting/scale/resume_at anchors. Sync accepts master/angles/by. Multicam accepts a switch list. Observations filter or map source times; analysis detects local speech, beats, onsets or shots and returns operations."""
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
        else:
            data = project.model_dump(mode="json")
        return {"revision": project.revision, **data}

    @app.tool()
    def edit(
        operations: list[dict] | None = None,
        expected_revision: int | None = None,
        action: Literal["apply", "undo", "redo", "branch", "promote", "discard"] = "apply",
        branch: str | None = None,
    ) -> dict[str, Any]:
        """Apply a batch as one revision, undo/redo, or manage a candidate branch."""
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
            scoped(apply(old, *ops))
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
        candidate = apply(old, *ops)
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
