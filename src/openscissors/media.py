"""Probe local sources and encode a snapshot with a continuous audio graph."""

import hashlib
import json
import os
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from .captions import encode, stage_fonts
from .edit import _change
from .ffmpeg_support import filter_complex_file_args
from .model import Asset, MediaInfo, Project
from .plan import Plan, plan
from .sound import graph
from .timing import FrameRange


def _run(args: list[str]) -> str:
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"{args[0]} failed: {result.stderr.strip()[-2000:]}")
    return result.stdout


def _has_alpha(pixel_format):
    import av

    if not pixel_format:
        return False
    try:
        return any(component.is_alpha for component in av.VideoFormat(pixel_format).components)
    except ValueError:
        return pixel_format.startswith(("yuva", "gbrap", "rgba", "bgra"))


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}


def _probe_image(asset_id: str, path: Path) -> Asset:
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(path) as image:
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError(
                    "Animated images are not still assets; convert to video first"
                )
            oriented = ImageOps.exif_transpose(image)
            width, height = oriented.size
            alpha = "A" in oriented.getbands() or "transparency" in image.info
    except UnidentifiedImageError as exc:
        raise ValueError(f"Unrecognized image format: {path}") from exc
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return Asset(
        kind="image",
        info=MediaInfo(alpha=alpha, width=width, height=height, fingerprint=digest),
        id=asset_id,
        path=str(path),
        streams=("video",),
    )


def probe(asset_id: str, path: Path | str) -> Asset:
    """Index the first video and audio streams over their common playable duration."""
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return _probe_image(asset_id, path)
    info = json.loads(
        _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(path),
            ]
        )
    )
    durations = {}
    selected = {}
    for stream in info["streams"]:
        kind = stream["codec_type"]
        if kind not in {"video", "audio"} or kind in durations:
            continue
        if stream.get("duration_ts") is not None and stream.get("time_base"):
            duration = int(stream["duration_ts"]) * Fraction(stream["time_base"])
        else:
            raw = stream.get("duration") or info.get("format", {}).get("duration")
            if not raw:
                raise ValueError(f"No finite {kind} duration for {path}")
            duration = Fraction(raw)
        durations[kind] = duration
        selected[kind] = stream
    if not durations:
        if selected.get("video"):
            from PIL import UnidentifiedImageError

            try:
                return _probe_image(asset_id, path)
            except UnidentifiedImageError:
                pass
        raise ValueError(f"No playable streams in {path}")
    video = selected.get("video", {})
    audio = selected.get("audio", {})
    fps = video.get("avg_frame_rate")
    tags = {
        k.lower(): v
        for stream in (info.get("format", {}), video)
        for k, v in stream.get("tags", {}).items()
    }
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return Asset(
        info=MediaInfo(
            alpha=_has_alpha(video.get("pix_fmt")),
            fps=fps if fps and fps not in ("0/0", "0/1") else None,
            width=video.get("width"),
            height=video.get("height"),
            rotation=next(
                (s["rotation"] for s in video.get("side_data_list", []) if "rotation" in s),
                int(tags.get("rotate", 0)),
            ),
            aspect=video.get("sample_aspect_ratio"),
            color=video.get("color_space"),
            transfer=video.get("color_transfer"),
            layout=audio.get("channel_layout"),
            timecode=tags.get("timecode"),
            fingerprint=digest,
        ),
        id=asset_id,
        path=str(path),
        duration=min(durations.values()),
        streams=tuple(durations),
    )


def resolve_nested(project, seq, root, cancelled=None):
    """Bake referenced sequences to reusable lossless intermediates, bottom up."""
    children = {c.asset for t in seq.tracks for c in t.clips if c.nested}
    if not children:
        return project, seq
    assets = list(project.assets)
    mapping = {}
    cache = root / ".osc" / "nested"
    cache.mkdir(parents=True, exist_ok=True)
    for name in sorted(children):
        child = project.sequence(name)
        resolved, flat = resolve_nested(project, child, root, cancelled)
        key = ["nest-v2", flat.model_dump_json()]
        for style in flat.styles:
            if style.font_file:
                font = (root / style.font_file).resolve(strict=True)
                key.extend([str(font), font.stat().st_size, font.stat().st_mtime_ns])
        for track in flat.tracks:
            for clip in track.clips:
                asset = resolved.asset(clip.asset)
                key.append(asset.model_dump_json())
                for path in (asset.path, clip.picture.grade.lut):
                    if path:
                        file = (root / path).resolve(strict=True)
                        key.extend([str(file), file.stat().st_size, file.stat().st_mtime_ns])
        digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        path = cache / f"{digest}.mkv"
        if not path.is_file():
            try:
                render(resolved, name, path, root=root, cancelled=cancelled, _intermediate=True)
            except FileExistsError:
                if not path.is_file():
                    raise
        id_ = f"nested_{digest}"
        while any(a.id == id_ for a in assets):
            id_ += "_"
        mapping[name] = id_
        assets.append(
            Asset(
                id=id_,
                path=str(path.resolve()),
                duration=child.duration_frames / child.fps,
                streams=["video", "audio"],
            )
        )
    tracks = [
        _change(
            t,
            clips=[
                _change(c, asset=mapping[c.asset], nested=False) if c.nested else c
                for c in t.clips
            ],
        )
        for t in seq.tracks
    ]
    flat = _change(seq, tracks=tracks)
    return Project(assets=assets, sequences=[flat], revision=project.revision), flat


def _render_impl(
    project: Project,
    sequence: str,
    output: Path | str,
    *,
    root: Path | str = ".",
    window: FrameRange | None = None,
    preview: bool = False,
    stats: dict | None = None,
    cancelled=None,
    overwrite: bool = False,
    progress=None,
    segmented: bool | None = None,
    segment_cache: bool = False,
    _intermediate: bool = False,
) -> Plan:
    """Render a snapshot to an MP4. Resolve relative media paths against root."""
    p = plan(project.sequence(sequence), window)
    if p.width % 2 or p.height % 2:
        raise ValueError("H.264 4:2:0 output needs even dimensions")
    output = Path(output).resolve()
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    if not output.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {output.parent}")
    total = p.window.length

    def report(phase: str, rendered: int) -> None:
        if progress is not None:
            progress({"phase": phase, "rendered": rendered, "total": total})
    project, seq = resolve_nested(project, project.sequence(sequence), Path(root), cancelled)
    auto = segmented is None and not preview and not _intermediate
    force = segmented if (not preview and not _intermediate) else None
    if auto or force is not None:
        from .segmented import is_hybrid, partition, render_segmented

        spans = partition(project, seq, p.window, Path(root))
        if force is True or (auto and is_hybrid(spans)):
            if stats is not None:
                stats["mode"] = "segmented"
                stats["segments"] = [span.model_dump(mode="json") for span in spans]
            return render_segmented(
                project,
                seq,
                p,
                Path(root),
                output,
                segments=spans,
                cancelled=cancelled,
                progress=progress,
                overwrite=overwrite,
                segment_cache=bool(segment_cache)
                and not preview
                and not _intermediate,
                stats=stats,
            )
    paths = {a.id: Path(root) / a.path for a in project.assets}
    inputs = {}
    args = ["ffmpeg", "-nostdin", "-n", "-v", "error", "-filter_complex_threads", "1"]
    audio = [
        c
        for t in seq.tracks
        if t.kind == "audio" and not t.muted
        for c in t.clips
        if c.enabled and c.span.start < p.window.end
    ]
    from .native import cuts, eligible
    from .video import frames

    native = not preview and not _intermediate and eligible(project, seq, p, Path(root))
    if native:
        args.extend(["-progress", "pipe:1", "-nostats"])
    if not native:
        args.extend(
            [
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{p.width}x{p.height}",
                "-framerate",
                str(p.fps),
                "-i",
                "pipe:0",
            ]
        )
    for item in [*audio, *(p.layers if native else ())]:
        if item.asset not in inputs:
            inputs[item.asset] = len(inputs) + int(not native)
            args.extend(["-i", str(paths[item.asset].resolve(strict=True))])
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp, tempfile.TemporaryFile() as log:
        destination = Path(tmp) / "output.mp4"
        script = Path(tmp) / "filters.txt"
        filters = graph(seq, inputs, p.window.start, p.window.end)
        if native:
            filters = cuts(p, inputs, seq) + ";" + filters
        script.write_text(filters, encoding="utf8")
        args.extend(
            [
                *filter_complex_file_args(script),
                "-map",
                "[v]" if native else "0:v",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast" if preview else "medium",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                str(p.sample_rate),
                "-movflags",
                "+faststart",
                str(destination),
            ]
        )
        if native:
            args[-1:-1] = ["-r", str(p.fps)]
        if _intermediate:
            destination = Path(tmp) / "intermediate.mkv"
            args[args.index("-c:v") :] = [
                "-c:v",
                "ffv1",
                "-pix_fmt",
                "bgr0",
                "-c:a",
                "pcm_f32le",
                "-ar",
                str(p.sample_rate),
                str(destination),
            ]
        if seq.cues:
            (Path(tmp) / "text.ass").write_text(
                encode(seq, "ass", root=Path(root), burn_start=p.window.start), encoding="utf8"
            )
            stage_fonts(seq, Path(root), Path(tmp) / "fonts")
            args[-1:-1] = ["-vf", "ass=text.ass:fontsdir=fonts"]
        with subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if native else None,
            stderr=log,
            cwd=tmp,
        ) as proc:
            reader = None
            if native and proc.stdout is not None:

                def pump():
                    for raw in proc.stdout:
                        line = raw.decode(errors="replace").strip()
                        if line.startswith("frame="):
                            try:
                                count = int(line.split("=", 1)[1])
                            except ValueError:
                                continue
                            report("encoding", max(0, min(total, count)))

                from threading import Thread

                reader = Thread(target=pump, daemon=True)
                reader.start()
                report("encoding", 0)
            try:
                with proc.stdin as pipe:
                    if native:
                        while proc.poll() is None:
                            if cancelled and cancelled.is_set():
                                raise InterruptedError("Render cancelled")
                            try:
                                proc.wait(timeout=0.005)
                            except subprocess.TimeoutExpired:
                                continue
                    else:
                        report("rendering", 0)
                        stream = frames(project, seq, p.window, Path(root), preview, stats)
                        for index, data in enumerate(stream, 1):
                            if cancelled and cancelled.is_set():
                                raise InterruptedError("Render cancelled")
                            pipe.write(data)
                            report("rendering", index)
            except BrokenPipeError:
                pass
            except BaseException:
                proc.kill()
                raise
            finally:
                if reader is not None:
                    reader.join(timeout=1)
            if proc.wait():
                log.seek(0)
                raise ValueError(
                    "Encoding failed: " + log.read().decode(errors="replace")[-2000:]
                )
        if overwrite and output.exists():
            os.replace(destination, output)
        else:
            os.link(destination, output)
    report("finished", total)
    return p


def render(
    project: Project,
    sequence: str,
    output: Path | str,
    *,
    root: Path | str = ".",
    window: FrameRange | None = None,
    preview: bool = False,
    stats: dict | None = None,
    cancelled=None,
    overwrite: bool = False,
    progress=None,
    segmented: bool | None = None,
    segment_cache: bool = False,
    _intermediate: bool = False,
) -> Plan:
    """Render through the active-job guard so GC protects live caches."""
    if _intermediate:
        return _render_impl(
            project,
            sequence,
            output,
            root=root,
            window=window,
            preview=preview,
            stats=stats,
            cancelled=cancelled,
            overwrite=overwrite,
            progress=progress,
            segmented=segmented,
            segment_cache=segment_cache,
            _intermediate=True,
        )
    from .cache import active_job

    with active_job(Path(root), "preview" if preview else "render"):
        return _render_impl(
            project,
            sequence,
            output,
            root=root,
            window=window,
            preview=preview,
            stats=stats,
            cancelled=cancelled,
            overwrite=overwrite,
            progress=progress,
            segmented=segmented,
            segment_cache=segment_cache,
            _intermediate=False,
        )
