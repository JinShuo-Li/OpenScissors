"""Handler for the MCP `render` tool."""

from __future__ import annotations

import math
from threading import Event
from typing import Any, Literal
from uuid import uuid4

from ..timing import FrameRange
from ._context import (
    media,
    scene_remotion,
    scene_render,
    scene_schema,
    scoring_audio_io,
    scoring_render,
    scoring_studio,
)


def handle_render(
    ctx,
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
    opts = options or {}
    if not isinstance(opts, dict):
        raise ValueError("Render options must be an object")
    destination = ctx.local(output)
    job = uuid4().hex
    stop = Event()
    progress = {"phase": "queued", "rendered": 0, "total": None}

    def noticed(info):
        progress.update(info)

    project = ctx.store.load()
    revision = project.revision
    if kind == "sequence":
        if source is not None or opts:
            raise ValueError("Sequence renders do not accept source or options")

        def run():
            stats = {}
            result = media.render(
                project,
                sequence,
                destination,
                root=ctx.root,
                window=window,
                preview=preview,
                stats=stats,
                cancelled=stop,
                overwrite=overwrite,
                progress=noticed,
                segment_cache=bool(segment_cache) and not preview,
            )
            return {
                "output": str(destination),
                "frames": result.window.length,
                "cache": stats,
            }

    elif kind == "scene":
        if window is not None:
            raise ValueError("Scene renders use options.start/end rather than window")
        if not isinstance(source, str) or not source:
            raise ValueError("Scene render requires a source scene path or id")
        directory = opts.get("directory", ".")
        if not isinstance(directory, str):
            raise ValueError("Scene directory must be a project-relative path")
        base = ctx.local(directory)
        if not base.is_dir():
            raise NotADirectoryError(f"Scene directory does not exist: {directory}")
        scene_obj, _ = ctx.scene_target(source, base)
        props = opts.get("props")
        if props is not None and not isinstance(props, dict):
            raise ValueError("Scene render props must be a JSON object")
        resolved_props = scene_schema.resolve_props(scene_obj, props)
        fmt = opts.get("format", "video")
        if fmt not in ("still", "frames", "video", "overlay", "audio"):
            raise ValueError(
                "Scene render format must be still, frames, video, overlay or audio"
            )
        allowed = {
            "still": {"frame", "width", "height", "transparent"},
            "frames": {"start", "end", "pattern", "width", "height", "transparent"},
            "video": {"mux_audio"},
            "overlay": {"start", "end", "codec", "with_audio", "opaque", "width", "height"},
            "audio": {"codec"},
        }[fmt] | {"props", "format", "directory"}
        unknown = sorted(set(opts) - allowed)
        if unknown:
            raise ValueError(f"Unknown scene render option: {unknown[0]}")

        def integer(key, default=None, minimum=0):
            value = opts.get(key, default)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"Scene render option {key} must be an integer")
            if value < minimum:
                raise ValueError(
                    f"Scene render option {key} must be at least {minimum}"
                )
            return value

        def boolean(key, default=False):
            value = opts.get(key, default)
            if not isinstance(value, bool):
                raise ValueError(f"Scene render option {key} must be a boolean")
            return value

        def text(key, default=None):
            value = opts.get(key, default)
            if value is None:
                return None
            if not isinstance(value, str) or not value:
                raise ValueError(f"Scene render option {key} must be a nonempty string")
            return value

        width = integer("width", minimum=1)
        height = integer("height", minimum=1)
        start = integer("start", 0)
        end = integer("end")
        transparent = boolean("transparent", False)
        frame = integer("frame", 0)
        pattern = text("pattern")
        codec = text("codec")
        mux_audio = boolean("mux_audio", True)
        with_audio = boolean("with_audio", False)
        opaque = boolean("opaque", False)
        if fmt in ("frames", "overlay") and end is not None and end <= start:
            raise ValueError("Frame range [start, end) must be nonempty")

        def run():
            if fmt == "still":
                result = scene_render.render_still(
                    scene_obj,
                    destination,
                    props=resolved_props,
                    frame=frame,
                    root=ctx.root,
                    width=width,
                    height=height,
                    transparent=transparent,
                    overwrite=overwrite,
                    cancelled=stop,
                    progress=noticed,
                )
            elif fmt == "frames":
                result = scene_render.render_frames(
                    scene_obj,
                    destination,
                    props=resolved_props,
                    start=start,
                    end=end,
                    pattern=pattern or scene_render.DEFAULT_FRAME_PATTERN,
                    root=ctx.root,
                    width=width,
                    height=height,
                    transparent=transparent,
                    overwrite=overwrite,
                    cancelled=stop,
                    progress=noticed,
                )
            elif fmt == "audio":
                result = scene_render.render_audio(
                    scene_obj,
                    destination,
                    props=resolved_props,
                    root=ctx.root,
                    codec=codec or "pcm_s16le",
                    overwrite=overwrite,
                    cancelled=stop,
                    progress=noticed,
                )
            elif fmt == "overlay":
                result = scene_render.render_overlay(
                    scene_obj,
                    destination,
                    props=resolved_props,
                    start=start,
                    end=end,
                    root=ctx.root,
                    width=width,
                    height=height,
                    transparent=not opaque,
                    codec=codec or "prores4444",
                    with_audio=with_audio,
                    overwrite=overwrite,
                    cancelled=stop,
                    progress=noticed,
                )
            else:
                result = scene_render.render_video(
                    scene_obj,
                    destination,
                    props=resolved_props,
                    root=ctx.root,
                    mux_audio=mux_audio,
                    preview=preview,
                    overwrite=overwrite,
                    cancelled=stop,
                    progress=noticed,
                )
            return ctx.scene_render_payload(result)

    elif kind == "remotion":
        if window is not None:
            raise ValueError("Remotion renders use options.frame_range rather than window")
        if not isinstance(source, str) or not source:
            raise ValueError("Remotion render requires a source project directory")
        unknown = sorted(
            set(opts)
            - {
                "composition",
                "entry",
                "props",
                "codec",
                "pixel_format",
                "opaque",
                "muted",
                "frame_range",
                "timeout",
            }
        )
        if unknown:
            raise ValueError(f"Unknown Remotion render option: {unknown[0]}")
        project_dir = ctx.local(source)
        if not project_dir.is_dir():
            raise NotADirectoryError(f"Remotion project directory does not exist: {source}")
        composition = opts.get("composition")
        if not isinstance(composition, str) or not composition:
            raise ValueError("Remotion render requires options.composition")
        entry = opts.get("entry", "index.tsx")
        if not isinstance(entry, str) or not entry:
            raise ValueError("Remotion entry must be a nonempty string")
        props = opts.get("props") or {}
        if not isinstance(props, dict):
            raise ValueError("Remotion render props must be a JSON object")
        codec = opts.get("codec", "prores4444")
        pixel_format = opts.get("pixel_format", "yuva444p10le")
        if not isinstance(codec, str) or not codec:
            raise ValueError("Remotion codec must be a nonempty string")
        if not isinstance(pixel_format, str) or not pixel_format:
            raise ValueError("Remotion pixel_format must be a nonempty string")
        opaque = opts.get("opaque", False)
        muted = opts.get("muted", False)
        if not isinstance(opaque, bool) or not isinstance(muted, bool):
            raise ValueError("Remotion opaque and muted options must be booleans")
        frame_range = opts.get("frame_range")
        if frame_range is not None:
            if (
                not isinstance(frame_range, (list, tuple))
                or len(frame_range) != 2
                or any(
                    isinstance(value, bool) or not isinstance(value, int)
                    for value in frame_range
                )
            ):
                raise ValueError("Remotion frame_range must be two integers")
            if frame_range[0] < 0 or frame_range[1] <= frame_range[0]:
                raise ValueError("Remotion frame_range must be a nonempty [start, end)")
            frame_range = (frame_range[0], frame_range[1])
        timeout = opts.get("timeout", 600.0)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("Remotion timeout must be a number")
        timeout = float(timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Remotion timeout must be positive and finite")
        if not destination.parent.is_dir():
            raise ValueError(f"Output directory does not exist: {destination.parent}")
        if destination.exists() and not overwrite:
            raise FileExistsError(destination)
        if not scene_remotion.is_trusted(project_dir, entry=entry):
            raise ValueError(
                "Remotion project is not trusted; trust it explicitly with the CLI first"
            )

        def run():
            return scene_remotion.render_composition(
                project_dir,
                composition,
                destination,
                entry=entry,
                props=props,
                timeout=timeout,
                cancelled=stop.is_set,
                codec=codec,
                pixel_format=pixel_format,
                transparent=not opaque,
                muted=muted,
                frame_range=frame_range,
                overwrite=overwrite,
            )

    elif kind == "sfx":
        if source is not None or window is not None or set(opts) - {"effect", "seconds", "seed"}:
            raise ValueError("SFX takes only effect, seconds and seed in options")
        if not isinstance(opts.get("effect"), str) or opts["effect"] not in scoring_studio.EFFECTS:
            raise ValueError("Choose an effect from discover().scoring.palette.effects")
        if not destination.parent.is_dir() or destination.suffix.lower() != ".wav":
            raise ValueError("Choose a local WAV file in an existing directory")
        if destination.exists() and not overwrite:
            raise FileExistsError(destination)

        def run():
            if stop.is_set():
                raise InterruptedError("Render cancelled")
            progress.update(phase="rendering")
            report = scoring_studio.write_effect(output=destination, overwrite=overwrite, **opts)
            progress.update(phase="finished", rendered=report["samples"], total=report["samples"])
            return {"kind": "sfx", **report}

    elif kind == "score":
        if window is not None:
            raise ValueError("Score renders use options start/end rather than window")
        unknown = sorted(
            set(opts)
            - {
                "score",
                "exercise",
                "style",
                "style_bars",
                "bpm",
                "performance",
                "seed",
                "fps",
                "sample_rate",
                "resolution",
                "plan_id",
                "start_sample",
                "end_sample",
                "start_position",
                "end_position",
                "preroll_samples",
                "worker_buffer",
                "include_worker",
                "delivery",
                "format",
                "base_name",
            }
        )
        if unknown:
            raise ValueError(f"Unknown score render option: {unknown[0]}")
        if "style" not in opts and ("style_bars" in opts or "bpm" in opts):
            raise ValueError("style_bars and bpm require a style")
        score_opts = dict(opts)
        if source is not None:
            if not isinstance(source, str) or not source:
                raise ValueError(
                    "Score render source must be a project-relative score path"
                )
            if score_opts.get("score") is not None:
                raise ValueError(
                    "Specify the score file via source or options.score, not both"
                )
            score_opts["score"] = source
        score, performance, source_meta = ctx.load_score_source(score_opts)
        seed = opts.get("seed", 0 if "style" in opts else 1)
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("Score render seed must be an integer")
        plan = ctx.score_plan_from_options(score, performance, opts)
        delivery = opts.get("delivery", False)
        if not isinstance(delivery, bool):
            raise ValueError("Score render delivery option must be a boolean")
        explicit_format = opts.get("format")
        if explicit_format is not None and explicit_format not in ("wav", "flac"):
            raise ValueError("Score render format must be wav or flac")
        if delivery:
            fmt = explicit_format or "wav"
            base_name = opts.get("base_name", "master")
            if (
                not isinstance(base_name, str)
                or not base_name
                or "/" in base_name
                or "\\" in base_name
                or base_name in (".", "..")
            ):
                raise ValueError("Score delivery base_name must be a safe filename")
            if not destination.parent.is_dir():
                raise ValueError(
                    f"Output directory does not exist: {destination.parent}"
                )
            if destination.exists():
                if not destination.is_dir():
                    raise NotADirectoryError(
                        f"Score delivery output is not a directory: {destination}"
                    )
                if not overwrite and any(destination.iterdir()):
                    raise FileExistsError(destination)
        else:
            suffix = destination.suffix.lower()
            if suffix not in (".wav", ".flac"):
                raise ValueError("Score render output must end with .wav or .flac")
            fmt = suffix[1:]
            if explicit_format is not None and explicit_format != fmt:
                raise ValueError(
                    "Score render format must match the output suffix"
                )
            base_name = "master"
            if destination.exists() and not overwrite:
                raise FileExistsError(destination)
            if not destination.parent.is_dir():
                raise ValueError(
                    f"Output directory does not exist: {destination.parent}"
                )

        def run():
            if stop.is_set():
                raise InterruptedError("Render cancelled")
            progress.update(phase="rendering", total=plan.cue_length_samples)
            result = scoring_render.render_plan_audio(plan, seed=seed)
            if stop.is_set():
                raise InterruptedError("Render cancelled")
            summary = scoring_render.render_plan_summary(result)
            if delivery:
                report = scoring_render.export_delivery(
                    result,
                    destination,
                    base_name=base_name,
                    format=fmt,
                    score=score,
                    performance=performance,
                )
                progress.update(
                    phase="finished",
                    rendered=plan.cue_length_samples,
                    total=plan.cue_length_samples,
                )
                return {
                    "output": str(destination),
                    "kind": "score_delivery",
                    "source": source_meta,
                    "plan_id": plan.id,
                    "summary": summary,
                    "report": report.model_dump(mode="json"),
                    "written": {
                        "master": report.master_file,
                        "manifest": report.manifest_file,
                        "directory": str(destination),
                    },
                }
            checksum, size = scoring_audio_io.write_audio_file(
                destination,
                result.master,
                format=fmt,
                sample_rate=plan.sample_rate,
            )
            progress.update(
                phase="finished",
                rendered=plan.cue_length_samples,
                total=plan.cue_length_samples,
            )
            return {
                "output": str(destination),
                "kind": "score",
                "source": source_meta,
                "plan_id": plan.id,
                "format": fmt,
                "frames": int(result.master.shape[0]),
                "sample_rate": plan.sample_rate,
                "checksum": checksum,
                "bytes": size,
                "summary": summary,
            }

    else:
        raise ValueError("Render kind must be sequence, scene, remotion, score or sfx")

    with ctx.guard:
        ctx.tasks[job] = (ctx.pool.submit(run), stop, revision, progress)
    return {"id": job, "revision": revision}
