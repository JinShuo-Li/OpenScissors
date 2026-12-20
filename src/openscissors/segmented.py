"""Hybrid per-segment rendering: native FFmpeg spans plus software spans.

The requested window is partitioned where layer visibility changes or where a
same-track transition begins or ends. Spans that stay inside the native filter
graph render directly in FFmpeg; other spans use the frame compositor. One
continuous audio graph and one final encode preserve a single presentation
clock across the concatenated video.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import native
from .ffmpeg_support import filter_complex_file_args
from .model import Project, Sequence
from .plan import plan
from .timing import FrameRange, Record
from .video import frames


class Segment(Record):
    span: FrameRange
    native: bool = False

    @property
    def start(self) -> int:
        return self.span.start

    @property
    def end(self) -> int:
        return self.span.end


def transition_windows(seq: Sequence) -> list[tuple[int, int]]:
    """Half-open timeline windows where a same-track transition blends frames."""
    windows = []
    for track in seq.tracks:
        if track.kind != "video" or track.muted:
            continue
        for index, clip in enumerate(track.clips):
            if index and clip.enabled and clip.transition and track.clips[index - 1].enabled:
                previous = track.clips[index - 1]
                if previous.span.end == clip.span.start:
                    length = clip.transition.frames
                    left = length // 2
                    cut = clip.span.start
                    windows.append((cut - left, cut + (length - left)))
    return windows


def _boundaries(seq: Sequence, window: FrameRange) -> list[int]:
    points = {window.start, window.end}
    for track in seq.tracks:
        if track.kind != "video" or track.muted:
            continue
        for clip in track.clips:
            if not clip.enabled:
                continue
            for point in (clip.span.start, clip.span.end):
                if window.start < point < window.end:
                    points.add(point)
    for left, right in transition_windows(seq):
        for point in (left, right):
            if window.start < point < window.end:
                points.add(point)
    for transition in seq.transitions:
        for point in (transition.start, transition.end):
            if window.start < point < window.end:
                points.add(point)
    return sorted(points)


def _has_transition(seq: Sequence, segment: FrameRange) -> bool:
    for left, right in transition_windows(seq):
        if max(left, segment.start) < min(right, segment.end):
            return True
    for gt in seq.transitions:
        if max(gt.start, segment.start) < min(gt.end, segment.end):
            return True
    return False


def _eligible_segment(project: Project, seq: Sequence, segment: FrameRange, root: Path) -> bool:
    if seq.background != "#000000":
        return False
    if segment.length < 2 or _has_transition(seq, segment):
        return False
    sub = plan(seq, segment)
    if not sub.video or len(sub.video) > 128 or len(sub.layers) > 128:
        return False
    clips = {c.id: c for t in seq.tracks for c in t.clips}
    for item in sub.layers:
        clip = clips[item.clip_id]
        if (
            item.nested
            or native._rectangle(clip.picture, sub) is None
            or clip.rate != 1
            or clip.end_rate is not None
        ):
            return False
        if (item.source_in * seq.fps).denominator != 1:
            return False
    for name in {clips[item.clip_id].asset for item in sub.layers}:
        asset = project.asset(name)
        info = asset.info
        if asset.kind != "media" or info.alpha:
            return False
        if (info.width, info.height, info.fps, info.rotation) != (
            sub.width,
            sub.height,
            sub.fps,
            0,
        ):
            return False
        path = (root / asset.path).resolve(strict=True)
        stat = path.stat()
        if not native._regular(path, stat.st_mtime_ns, stat.st_size, sub.fps):
            return False
    return True


def partition(
    project: Project, seq: Sequence, window: FrameRange, root: Path
) -> list[Segment]:
    """Split a window into contiguous spans with a per-span render strategy."""
    points = _boundaries(seq, window)
    segments = []
    for start, end in zip(points, points[1:], strict=False):
        span = FrameRange(start=start, end=end)
        segments.append(Segment(span=span, native=_eligible_segment(project, seq, span, root)))
    return segments


def is_hybrid(segments: list[Segment]) -> bool:
    return len(segments) > 1 and any(s.native for s in segments) and any(
        not s.native for s in segments
    )


def _fps(seq: Sequence) -> str:
    return f"{seq.fps.numerator}/{seq.fps.denominator}"


def _timebase(seq: Sequence) -> str:
    tick = 1 / seq.fps
    return f"{tick.numerator}/{tick.denominator}"


def _render_native_segment(project, seq, span: FrameRange, root: Path, out: Path, cancelled):
    sub = plan(seq, span)
    assets = list(dict.fromkeys(item.asset for item in sub.layers))
    if not assets:
        raise ValueError("Native segment needs at least one source")
    script = out.with_suffix(".filters.txt")
    script.write_text(
        native.cuts(sub, {asset: index for index, asset in enumerate(assets)}, seq),
        encoding="utf8",
    )
    args = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-filter_complex_threads", "1"]
    for asset in assets:
        args.extend(["-i", str((root / project.asset(asset).path).resolve(strict=True))])
    args.extend(
        [
            *filter_complex_file_args(script),
            "-map",
            "[v]",
            "-an",
            "-c:v",
            "ffv1",
            "-pix_fmt",
            "yuv420p",
            "-r",
            _fps(seq),
            str(out),
        ]
    )
    with tempfile.TemporaryFile() as log, subprocess.Popen(args, stderr=log) as proc:
        while proc.poll() is None:
            if cancelled and cancelled.is_set():
                proc.kill()
                raise InterruptedError("Render cancelled")
            try:
                proc.wait(timeout=0.005)
            except subprocess.TimeoutExpired:
                continue
        if proc.wait():
            log.seek(0)
            raise ValueError(
                "Encoding failed: " + log.read().decode(errors="replace")[-2000:]
            )


def _render_software_segment(
    project,
    seq,
    span: FrameRange,
    root: Path,
    out: Path,
    cancelled,
    on_frame=None,
):
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{seq.width}x{seq.height}",
        "-framerate",
        _fps(seq),
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "ffv1",
        "-pix_fmt",
        "yuv420p",
        "-r",
        _fps(seq),
        str(out),
    ]
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        args, stdin=subprocess.PIPE, stderr=log
    ) as proc:
        try:
            with proc.stdin as pipe:
                for data in frames(project, seq, span, root, preview=False):
                    if cancelled and cancelled.is_set():
                        raise InterruptedError("Render cancelled")
                    pipe.write(data)
                    if on_frame is not None:
                        on_frame()
        except BrokenPipeError:
            pass
        except BaseException:
            proc.kill()
            raise
        if proc.wait():
            log.seek(0)
            raise ValueError(
                "Encoding failed: " + log.read().decode(errors="replace")[-2000:]
            )


def _video_graph(seq: Sequence, count: int, captions: bool) -> list[str]:
    fps = _fps(seq)
    tick = _timebase(seq)
    lines = []
    for index in range(count):
        lines.append(
            f"[{index}:v:0]fps={fps},format=yuv420p,setsar=1,settb=expr={tick},"
            f"setpts=N[sv{index}]"
        )
    labels = "".join(f"[sv{index}]" for index in range(count))
    tail = f"{labels}concat=n={count}:v=1:a=0,settb=expr={tick},setpts=N"
    if captions:
        lines.append(tail + "[vcat]")
        lines.append("[vcat]ass=text.ass:fontsdir=fonts[vfinal]")
    else:
        lines.append(tail + "[vfinal]")
    return lines


def render_segmented(
    project: Project,
    seq: Sequence,
    p,
    root: Path,
    output: Path,
    *,
    segments: list[Segment] | None = None,
    cancelled=None,
    progress=None,
    overwrite: bool = False,
    segment_cache: bool = False,
    stats: dict | None = None,
):
    """Render the plan window with per-span strategies and one final encode."""
    from .captions import encode, stage_fonts
    from .sound import graph

    root = Path(root)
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

    segments = segments or partition(project, seq, p.window, root)
    cache = None
    cache_settings = None
    decisions: list[dict] = []
    cache_hits = cache_misses = cache_unsafe = cache_stored = 0
    reused_frames = rendered_frames = 0
    if segment_cache:
        from .preview import (
            PRIMARY_KINDS,
            SegmentCache,
            default_segment_settings,
            region_dependencies,
            segment_key,
            segment_safety,
        )

        cache = SegmentCache(root)
        cache_settings = default_segment_settings(seq)
    audio_clips = [
        clip
        for track in seq.tracks
        if track.kind == "audio" and not track.muted
        for clip in track.clips
        if clip.enabled and clip.span.start < p.window.end
    ]
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        tmpdir = Path(tmp)
        segment_files = []
        done = 0
        for index, segment in enumerate(segments):
            if cancelled and cancelled.is_set():
                raise InterruptedError("Render cancelled")
            target = tmpdir / f"segment-{index:04d}.mkv"
            key = None
            safety = None
            lookup = None
            dependencies = None
            if cache is not None:
                dependencies = region_dependencies(
                    project, seq, segment.span, root, preview=False
                )
                key = segment_key(
                    project,
                    seq,
                    segment.span,
                    root,
                    native=segment.native,
                    settings=cache_settings,
                    dependencies=dependencies,
                )
                safety = segment_safety(
                    project,
                    seq,
                    segment.span,
                    p.window,
                    root,
                    settings=cache_settings,
                )
                if safety["safe"]:
                    lookup = cache.lookup(key)
                    if lookup["cached"]:
                        shutil.copyfile(lookup["path"], target)
                        cache_hits += 1
                        reused_frames += segment.span.length
                        done += segment.span.length
                        report("encoding", done)
                        decisions.append(
                            {
                                "index": index,
                                "span": segment.span.model_dump(mode="json"),
                                "native": segment.native,
                                "key": key,
                                "decision": "reuse",
                                "reason": lookup["reason"],
                                "explanation": (
                                    "segment dependencies unchanged and cached "
                                    "lossless output is valid; reused finished video"
                                ),
                                "stored": False,
                                "safety": {"safe": True, "reasons": []},
                            }
                        )
                        segment_files.append(target)
                        continue
                else:
                    cache_unsafe += 1
            if segment.native:
                report("encoding", done)
                _render_native_segment(
                    project, seq, segment.span, root, target, cancelled
                )
                done += segment.span.length
                report("encoding", done)
            else:
                report("rendering", done)
                count = [0]

                def ticked(count=count, done=done):
                    count[0] += 1
                    report("rendering", done + count[0])

                _render_software_segment(
                    project, seq, segment.span, root, target, cancelled, ticked
                )
                done += segment.span.length
            if cache is not None:
                rendered_frames += segment.span.length
                if safety is not None and safety["safe"]:
                    cache_misses += 1
                    if cancelled and cancelled.is_set():
                        raise InterruptedError("Render cancelled")
                    stored = cache.store(
                        key,
                        target,
                        {
                            "kind": "lossless-video",
                            "sequence": seq.id,
                            "span": segment.span.model_dump(mode="json"),
                            "native": segment.native,
                            "settings": cache_settings,
                            "dependencies": {
                                "digest": dependencies["digest"],
                                "kinds": {
                                    k: dependencies["kinds"][k]["key"]
                                    for k in PRIMARY_KINDS
                                },
                                "factors": dependencies["factors"],
                            },
                            "extension": ".mkv",
                        },
                    )
                    cache_stored += 1
                    decisions.append(
                        {
                            "index": index,
                            "span": segment.span.model_dump(mode="json"),
                            "native": segment.native,
                            "key": key,
                            "decision": "render",
                            "reason": lookup["reason"] if lookup else "miss",
                            "explanation": (
                                "segment was not in the finished-segment cache ("
                                + (lookup["reason"] if lookup else "miss")
                                + "); rendered and stored atomically"
                            ),
                            "stored": True,
                            "bytes": stored["bytes"],
                            "safety": {"safe": True, "reasons": []},
                        }
                    )
                else:
                    decisions.append(
                        {
                            "index": index,
                            "span": segment.span.model_dump(mode="json"),
                            "native": segment.native,
                            "key": key,
                            "decision": "render",
                            "reason": "unsafe",
                            "explanation": (
                                "segment rendered without caching because boundary "
                                "safety checks failed: "
                                + "; ".join(
                                    f"{item['check']}: {item['reason']}"
                                    for item in safety["reasons"]
                                )
                            ),
                            "stored": False,
                            "safety": {
                                "safe": False,
                                "reasons": safety["reasons"],
                            },
                        }
                    )
            segment_files.append(target)
        if stats is not None and cache is not None:
            stats["segment_cache"] = {
                "enabled": True,
                "hits": cache_hits,
                "misses": cache_misses,
                "unsafe": cache_unsafe,
                "stored": cache_stored,
                "reused_frames": reused_frames,
                "rendered_frames": rendered_frames,
                "settings": cache_settings,
                "decisions": decisions,
            }

        asset_inputs: dict[str, int] = {}
        for clip in audio_clips:
            if clip.asset not in asset_inputs:
                asset_inputs[clip.asset] = len(segment_files) + len(asset_inputs)
        args = [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-filter_complex_threads",
            "1",
        ]
        for path in segment_files:
            args.extend(["-i", str(path)])
        for asset_id in asset_inputs:
            args.extend(["-i", str((root / project.asset(asset_id).path).resolve(strict=True))])
        audio_graph = graph(seq, asset_inputs, p.window.start, p.window.end)
        video_lines = _video_graph(seq, len(segment_files), bool(seq.cues))
        script = tmpdir / "filters.txt"
        script.write_text(";".join([*video_lines, audio_graph]), encoding="utf8")
        if seq.cues:
            (tmpdir / "text.ass").write_text(
                encode(seq, "ass", root=root, burn_start=p.window.start), encoding="utf8"
            )
            stage_fonts(seq, root, tmpdir / "fonts")
        destination = tmpdir / "output.mp4"
        args.extend(
            [
                *filter_complex_file_args(script),
                "-map",
                "[vfinal]",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                str(p.sample_rate),
                "-movflags",
                "+faststart",
                "-r",
                _fps(seq),
                str(destination),
            ]
        )
        report("encoding", total)
        with tempfile.TemporaryFile() as log, subprocess.Popen(
            args, stderr=log, cwd=tmpdir
        ) as proc:
            while proc.poll() is None:
                if cancelled and cancelled.is_set():
                    proc.kill()
                    raise InterruptedError("Render cancelled")
                try:
                    proc.wait(timeout=0.005)
                except subprocess.TimeoutExpired:
                    continue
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
