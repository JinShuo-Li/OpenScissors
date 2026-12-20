"""Project-bound stdio bridge. No shell, script evaluation or network listener."""

from __future__ import annotations

import importlib
import sys
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from ._server._context import (
    ServerContext,
    View,
    _lazy,
    _LazyModule,
    _schema,
    analysis,
    brands,
    components,
    delivery,
    edit_ops,
    handoff,
    interchange,
    library,
    media,
    multicam,
    observations,
    packaging,
    player,
    providers,
    scene_evaluate,
    scene_patch,
    scene_remotion,
    scene_render,
    scene_schema,
    scoring_audio_io,
    scoring_clock,
    scoring_exercises,
    scoring_instruments,
    scoring_models,
    scoring_one_clock,
    scoring_performance,
    scoring_render,
    scoring_studio,
    skills_module,
    tracking,
    workers,
)
from ._server._discover import handle_discover
from ._server._edit import handle_edit
from ._server._inspect import handle_inspect
from ._server._query import handle_query
from ._server._render import handle_render
from .timing import FrameRange

__all__ = [
    "View",
    "_LazyModule",
    "_lazy",
    "_preload_windows_native_runtime",
    "_schema",
    "analysis",
    "brands",
    "components",
    "delivery",
    "edit_ops",
    "handoff",
    "interchange",
    "library",
    "media",
    "multicam",
    "observations",
    "packaging",
    "player",
    "providers",
    "scene_evaluate",
    "scene_patch",
    "scene_remotion",
    "scene_render",
    "scene_schema",
    "scoring_audio_io",
    "scoring_clock",
    "scoring_exercises",
    "scoring_instruments",
    "scoring_models",
    "scoring_one_clock",
    "scoring_performance",
    "scoring_render",
    "scoring_studio",
    "serve",
    "skills_module",
    "tracking",
    "workers",
]


def _preload_windows_native_runtime() -> None:
    # Windows native DLL initialization (NumPy/OpenCV) can deadlock while the
    # MCP stdio reader thread is blocked on stdin; load it before anyio starts.
    if sys.platform != "win32":
        return
    for name in (
        "numpy",
        "cv2",
        "av",
        "PIL.Image",
        "PIL.ImageDraw",
        "PIL.ImageFilter",
        "PIL.ImageFont",
        "PIL.ImageOps",
    ):
        importlib.import_module(name)


def serve(store):
    _preload_windows_native_runtime()
    app = FastMCP("OpenScissors")
    ctx = ServerContext(store)

    @app.tool()
    def discover(
        operation: str | None = None,
        component: str | None = None,
        include: list[str] | None = None,
        intent: str | None = None,
        skill: str | None = None,
        brand: str | None = None,
    ) -> dict[str, Any]:
        """List edit operations, components, editorial Skills and motion/scoring inventories, or fetch one operation schema, component detail (schema, presets, examples, Skill and cost on demand), workflow Skill body or brand pack."""
        return handle_discover(
            ctx,
            operation=operation,
            component=component,
            include=include,
            intent=intent,
            skill=skill,
            brand=brand,
        )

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
            "scenes",
            "remotion",
            "score",
            "instruments",
            "search",
            "cost",
            "handoff",
            "moments",
            "typography",
        ] = "project",
        sequence: str = "main",
        search: str = "",
        options: dict | None = None,
    ) -> dict[str, Any]:
        """Read a snapshot or propose edits. Probe accepts asset_id/path. Track accepts track/clip_id/box with optional start/end/step/weighting/scale/resume_at anchors. Sync accepts master/angles/by. Multicam accepts a switch list. Observations filter or map source times; analysis detects local speech, beats, onsets or shots and returns operations. Components lists packages by search/intent; instances lists generated instances with manual overrides; handles reports source handle availability per clip. Scenes lists, shows, inspects, reports metadata or returns native editable controls (action='controls') for project-local scene JSON via options action/scene/path/props/directory. Remotion queries the pinned inventory (options action='inventory' or 'report') or statically inspects a project without running code (action='inspect', directory, entry, props). Score selects built-in exercises (options.exercise) or project-local score/performance files and returns summaries, notes, chords, voices, clock points, performance or render plans via options.action. Instruments lists the instrument index, inspects one entry/coverage, or classifies audition candidates via options.action='auditions' and options.requested. Score action='edit_view' returns synchronized piano-roll/meter/tempo/notation/control lanes. Cost compares two revisions/branches and explains preview/delivery reuse via options before/after/window/sequence. Handoff verifies or runs an offline preflight on a project-relative package via options action/target. Moments runs read-only source/timeline mapping, cut neighborhoods, region classification, selection and repair inspection via options.action. Typography lists editable objects, glyph coverage, SVG requirements, rasterizer status and saved styles via options.action."""
        return handle_query(ctx, kind=kind, sequence=sequence, search=search, options=options)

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
        return handle_edit(
            ctx,
            operations=operations,
            expected_revision=expected_revision,
            action=action,
            branch=branch,
            component=component,
            component_action=component_action,
            instance=instance,
            preset=preset,
            selection=selection,
            params=params,
            tokens=tokens,
            inputs=inputs,
            reset=reset,
            speech_seconds=speech_seconds,
            dry_run=dry_run,
            scene=scene,
            patches=patches,
            score=score,
            target=target,
            request=request,
            force=force,
        )

    @app.tool()
    def inspect(
        kind: View = "plan",
        output: str | None = None,
        sequence: str = "main",
        window: FrameRange | None = None,
        solo: str | None = None,
        overwrite: bool = False,
        diagnostic: Literal["scene", "remotion", "score", "editorial"] | None = None,
        options: dict | None = None,
    ) -> dict[str, Any]:
        """Resolve source reads, generate an optional PNG, WAV or loudness report, or run optional scene, Remotion, score or editorial diagnostics without modifying projects or executing Remotion project code."""
        return handle_inspect(
            ctx,
            kind=kind,
            output=output,
            sequence=sequence,
            window=window,
            solo=solo,
            overwrite=overwrite,
            diagnostic=diagnostic,
            options=options,
        )

    @app.tool()
    def render(
        output: str,
        sequence: str = "main",
        window: FrameRange | None = None,
        preview: bool = False,
        overwrite: bool = False,
        kind: Literal["sequence", "scene", "remotion", "score", "sfx"] = "sequence",
        source: str | None = None,
        options: dict | None = None,
        segment_cache: bool = False,
    ) -> dict[str, Any]:
        """Queue an MP4 from the current immutable revision, a native scene preview/bounce, a trusted Remotion composition render, a score bounce or an SFX WAV. For score pass options.style, style_bars, bpm and seed. For sfx pass options.effect, seconds and seed. Poll jobs for completion."""
        return handle_render(
            ctx,
            output=output,
            sequence=sequence,
            window=window,
            preview=preview,
            overwrite=overwrite,
            kind=kind,
            source=source,
            options=options,
            segment_cache=segment_cache,
        )

    @app.tool()
    def jobs(job_id: str | None = None, cancel: bool = False) -> dict[str, Any]:
        """List session jobs or request cancellation by ID."""
        if cancel and not job_id:
            raise ValueError("Cancellation requires a job ID")
        with ctx.guard:
            selected = {job_id: ctx.tasks[job_id]} if job_id else ctx.tasks.copy()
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
