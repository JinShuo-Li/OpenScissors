"""Handler for the MCP `inspect` tool."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

from ..timing import FrameRange
from ._context import (
    View,
    scene_evaluate,
    scene_patch,
    scene_remotion,
    scene_schema,
)


def handle_inspect(
    ctx,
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
    if diagnostic is not None:
        opts = options or {}
        if not isinstance(opts, dict):
            raise ValueError("Diagnostic options must be an object")
        if diagnostic == "scene":
            spec = opts.get("scene")
            if not isinstance(spec, str) or not spec:
                raise ValueError("Scene diagnostic requires options.scene path or id")
            directory = opts.get("directory", ".")
            if not isinstance(directory, str):
                raise ValueError("Scene directory must be a project-relative path")
            base = ctx.local(directory)
            if not base.is_dir():
                raise NotADirectoryError(f"Scene directory does not exist: {directory}")
            scene_obj, scene_file = ctx.scene_target(spec, base)
            props = opts.get("props")
            if props is not None and not isinstance(props, dict):
                raise ValueError("Scene props must be a JSON object")
            resolved = scene_schema.resolve_props(scene_obj, props)
            effective = scene_schema.effective_metadata(scene_obj, resolved).model_dump(
                mode="json"
            )
            report: dict[str, Any] = {
                "valid": True,
                "id": scene_obj.id,
                "schema_version": scene_obj.schema_version,
                "scene": scene_file.relative_to(ctx.root).as_posix(),
                "layers": len(list(scene_schema.iter_layers(scene_obj.layers))),
                "resolved_props": resolved,
                "effective_metadata": effective,
                "metadata": scene_patch.scene_metadata_report(scene_obj),
            }
            frame = opts.get("frame")
            if frame is not None:
                if isinstance(frame, bool) or not isinstance(frame, (int, float)):
                    raise ValueError("Scene diagnostic frame must be a number")
                with scene_evaluate.SceneEvaluator(scene_obj, props=resolved, root=ctx.root) as evaluator:
                    evaluator.validate_assets()
                    array = evaluator.frame(frame)
                    report["frame"] = {
                        "frame": frame,
                        "shape": list(array.shape),
                        "mean": round(float(array.mean()), 6),
                        "alpha_mean": round(float(array[..., 3].mean()), 6)
                        if array.ndim == 3 and array.shape[2] == 4
                        else None,
                        "warnings": list(evaluator.warnings),
                    }
            return report
        if diagnostic == "score":
            score, performance, source_meta = ctx.load_score_source(opts)
            plan = ctx.score_plan_from_options(score, performance, opts)
            fps = ctx.rational_option(opts, "fps") or Fraction(30)
            sample_rate = ctx.score_int_option(opts, "sample_rate", minimum=1) or 48000
            return {
                "valid": True,
                "source": source_meta,
                "score_id": score.id,
                "clock": score.clock_summary(fps=fps, sample_rate=sample_rate),
                "plan": ctx.score_plan_summary(plan),
                "diagnostics": [
                    item.model_dump(mode="json") for item in plan.diagnostics
                ],
            }
        if diagnostic == "editorial":
            from .. import moments as editorial_moments
            from .. import repair as editorial_repair
            from .. import typography as editorial_typography
            from ..compare import resolve_variant

            action = opts.get("action")
            seq_name = opts.get("sequence", sequence)
            if not isinstance(seq_name, str) or not seq_name:
                raise ValueError("Editorial diagnostic sequence must be a string")

            def output_path(key: str) -> Path:
                raw = opts.get(key)
                if raw is None and key == "output":
                    raw = output
                if not isinstance(raw, str) or not raw:
                    raise ValueError(
                        f"Editorial diagnostic requires options.{key} path"
                    )
                return ctx.local(raw)

            def optional_window(key: str):
                raw = opts.get(key)
                if raw is None and key == "window":
                    raw = window
                if raw is None:
                    return None
                if isinstance(raw, FrameRange):
                    return raw
                if isinstance(raw, dict):
                    return FrameRange.model_validate(raw)
                if (
                    isinstance(raw, (list, tuple))
                    and len(raw) == 2
                    and all(
                        isinstance(item, int) and not isinstance(item, bool)
                        for item in raw
                    )
                ):
                    return FrameRange(start=raw[0], end=raw[1])
                raise ValueError(
                    f"Editorial diagnostic {key} must be two frames or a window object"
                )

            project = ctx.store.load()
            if action == "contact_sheet":
                frames = opts.get("frames")
                if frames is not None and (
                    not isinstance(frames, list)
                    or any(
                        isinstance(item, bool) or not isinstance(item, int)
                        for item in frames
                    )
                ):
                    raise ValueError("Contact sheet frames must be a list of integers")
                columns = opts.get("columns", 4)
                tile_width = opts.get("tile_width", 320)
                labels = opts.get("labels", True)
                if any(
                    isinstance(value, bool) or not isinstance(value, int)
                    for value in (columns, tile_width)
                ) or not isinstance(labels, bool):
                    raise ValueError(
                        "Contact sheet columns/tile_width must be integers and labels boolean"
                    )
                return editorial_moments.contact_sheet(
                    project,
                    ctx.root,
                    output_path("output"),
                    sequence=seq_name,
                    window=optional_window("window"),
                    frames=frames,
                    columns=columns,
                    tile_width=tile_width,
                    labels=labels,
                    overwrite=opts.get("overwrite", overwrite),
                )
            if action == "audio_excerpt":
                return editorial_moments.audio_excerpt(
                    project,
                    ctx.root,
                    output_path("output"),
                    sequence=seq_name,
                    window=optional_window("window"),
                    solo=opts.get("solo", solo),
                    overwrite=opts.get("overwrite", overwrite),
                )
            if action == "before_after_loop":
                before_raw = opts.get("before", "current")
                if not isinstance(before_raw, str):
                    raise ValueError("before_after_loop before must be a variant string")
                before_project, _ = resolve_variant(ctx.store, before_raw)
                max_frames = opts.get("max_frames", 12)
                tile_width = opts.get("tile_width", 320)
                animation = opts.get("animation", True)
                if any(
                    isinstance(value, bool) or not isinstance(value, int)
                    for value in (max_frames, tile_width)
                ) or not isinstance(animation, bool):
                    raise ValueError(
                        "before_after_loop max_frames/tile_width must be integers and animation boolean"
                    )
                return editorial_repair.before_after_loop(
                    before_project,
                    ctx.store,
                    ctx.root,
                    output_path("output"),
                    sequence=seq_name,
                    span=optional_window("span")
                    or optional_window("window")
                    or window,
                    instance=opts.get("instance"),
                    max_frames=max_frames,
                    tile_width=tile_width,
                    animation=animation,
                    overwrite=opts.get("overwrite", overwrite),
                )
            if action == "typography_preview":
                target = opts.get("target")
                if not isinstance(target, (str, dict)):
                    raise ValueError(
                        "typography_preview requires options.target string or object"
                    )
                raw_dir = opts.get("output_dir", opts.get("output"))
                if raw_dir is None:
                    raw_dir = output
                if not isinstance(raw_dir, str) or not raw_dir:
                    raise ValueError(
                        "typography_preview requires options.output_dir"
                    )
                output_dir = ctx.local(raw_dir)
                fallbacks = opts.get("fallback_fonts", [])
                if not isinstance(fallbacks, list) or any(
                    not isinstance(item, str) or not item for item in fallbacks
                ):
                    raise ValueError(
                        "typography_preview fallback_fonts must be a list of paths"
                    )
                scale = opts.get("scale", 1.0)
                if isinstance(scale, bool) or not isinstance(scale, (int, float)):
                    raise ValueError("typography_preview scale must be a number")
                style = opts.get("style")
                if style is not None and not isinstance(style, dict):
                    raise ValueError("typography_preview style must be an object")
                return editorial_typography.preview_typography(
                    project,
                    ctx.root,
                    target,
                    sequence=seq_name,
                    aspects=opts.get("aspects"),
                    output_dir=output_dir,
                    background=opts.get("background", "#101820"),
                    overwrite=opts.get("overwrite", overwrite),
                    style=style,
                    text=opts.get("text"),
                    scale=scale,
                    fallback_fonts=tuple(fallbacks),
                )
            raise ValueError(
                "Editorial diagnostic action must be contact_sheet, audio_excerpt, "
                "before_after_loop or typography_preview"
            )
        directory = opts.get("directory", ".")
        entry = opts.get("entry", "index.tsx")
        if not isinstance(directory, str) or not isinstance(entry, str):
            raise ValueError("Remotion directory and entry must be strings")
        project_dir = ctx.local(directory)
        if not project_dir.is_dir():
            raise NotADirectoryError(
                f"Remotion project directory does not exist: {directory}"
            )
        info = scene_remotion.runtime_diagnostics(project_dir, entry=entry)
        info["project"] = project_dir.relative_to(ctx.root).as_posix()
        info["trusted"] = scene_remotion.is_trusted(project_dir, entry=entry)
        info["project_execution"] = "none"
        return info
    from ..inspection import inspect as review

    return review(
        ctx.store.load(),
        ctx.root,
        kind,
        ctx.local(output) if output else None,
        sequence,
        window,
        solo,
        overwrite=overwrite,
    )
