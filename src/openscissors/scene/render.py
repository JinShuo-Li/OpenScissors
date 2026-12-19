"""Preview and output rendering for native OpenScissors scenes.

Still images, frame sequences and transparent overlays render directly through
the deterministic scene evaluator. Opaque video and muxed output compile to
ordinary project records and render through the existing planner, compositor,
audio graph and caption pipeline.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from ..media import render as render_project
from ..sound import graph as audio_graph
from .compile import CompiledScene, compile_scene
from .evaluate import SceneEvaluator, _is_cancelled
from .schema import Scene, canonical_scene_json, resolve_props

DEFAULT_FRAME_PATTERN = "frame_{:05d}.png"
CODEC_ARGS: dict[str, tuple[list[str], str]] = {
    "prores4444": (
        ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"],
        ".mov",
    ),
    "ffv1": (["-c:v", "ffv1", "-pix_fmt", "rgba"], ".mkv"),
    "png": (["-c:v", "png", "-pix_fmt", "rgba"], ".mov"),
}


@dataclass
class RenderResult:
    """Outcome of a native scene render."""

    path: Path
    kind: str
    frames: int
    width: int
    height: int
    fps: Fraction
    alpha: bool
    codec: str
    bytes: int
    files: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    report: dict[str, Any] = field(default_factory=dict)


def _check_output(path: Path, overwrite: bool) -> Path:
    resolved = Path(path).resolve()
    if resolved.exists() and resolved.is_dir():
        raise IsADirectoryError(f"Output is a directory: {resolved}")
    if resolved.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {resolved}")
    if not resolved.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {resolved.parent}")
    return resolved


def _install(temp_output: Path, destination: Path, overwrite: bool) -> None:
    if destination.exists():
        if not overwrite:
            raise FileExistsError(f"Output already exists: {destination}")
        os.replace(temp_output, destination)
        return
    try:
        os.link(temp_output, destination)
    except FileExistsError:
        if not overwrite:
            raise
        os.replace(temp_output, destination)


def _atomic_png(array: np.ndarray, destination: Path, overwrite: bool) -> None:
    image = Image.fromarray(array, "RGBA")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    if destination.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {destination}")
    temporary = destination.parent / f".tmp-{uuid.uuid4().hex}.png"
    try:
        temporary.write_bytes(buffer.getvalue())
        if destination.exists() and not overwrite:
            raise FileExistsError(f"Output already exists: {destination}")
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()


def _progress(progress, phase: str, rendered: int, total: int) -> None:
    if progress is not None:
        progress({"phase": phase, "rendered": rendered, "total": total})


def _wait_process(proc: subprocess.Popen, cancelled: Any, log) -> None:
    while True:
        if _is_cancelled(cancelled):
            proc.kill()
            proc.wait()
            raise InterruptedError("Render cancelled")
        try:
            code = proc.wait(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            continue
    if code:
        log.seek(0)
        message = log.read().decode(errors="replace")[-2000:]
        raise ValueError(f"Encoding failed: {message}")


def _codec_settings(
    codec: str, codec_options: dict[str, str] | None
) -> tuple[list[str], str]:
    if codec not in CODEC_ARGS:
        raise ValueError(
            f"Unsupported scene codec: {codec}; choose {', '.join(sorted(CODEC_ARGS))}"
        )
    args, suffix = CODEC_ARGS[codec]
    command = list(args)
    for key, value in sorted((codec_options or {}).items()):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError(f"Invalid codec option name: {key}")
        command.extend([f"-{key}", str(value)])
    return command, suffix


def _run_audio_project(
    compiled: CompiledScene,
    root: Path,
    output: Path,
    *,
    codec: str = "pcm_s16le",
    cancelled: Any = None,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_]+", codec):
        raise ValueError(f"Invalid audio codec name: {codec}")
    project = compiled.project
    sequence = project.sequence(compiled.sequence)
    args = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    inputs: dict[str, int] = {}
    for track in sequence.tracks:
        if track.kind != "audio" or track.muted:
            continue
        for clip in track.clips:
            if not clip.enabled or clip.span.start >= sequence.duration_frames:
                continue
            if clip.asset not in inputs:
                asset = project.asset(clip.asset)
                inputs[clip.asset] = len(inputs)
                args.extend(["-i", str((root / asset.path).resolve())])
    filters = audio_graph(sequence, inputs, 0, sequence.duration_frames)
    args.extend(
        [
            "-filter_complex",
            filters,
            "-map",
            "[a]",
            "-ar",
            str(sequence.sample_rate),
            "-c:a",
            codec,
            "-f",
            "wav",
            str(output),
        ]
    )
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log)
        try:
            _wait_process(proc, cancelled, log)
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if output.exists():
                output.unlink()
            raise


def render_still(
    scene: Scene,
    output: Path | str,
    *,
    props: dict[str, Any] | None = None,
    frame: int | float = 0,
    root: Path | str = ".",
    width: int | None = None,
    height: int | None = None,
    transparent: bool = False,
    overwrite: bool = False,
    cancelled: Any = None,
    progress=None,
) -> RenderResult:
    """Render a still PNG frame directly from the native evaluator."""
    destination = _check_output(Path(output), overwrite)
    resolved_props = resolve_props(scene, props)
    with SceneEvaluator(
        scene,
        props=resolved_props,
        root=root,
        width=width,
        height=height,
        transparent=transparent,
        cancelled=cancelled,
    ) as evaluator:
        evaluator.validate_assets()
        _progress(progress, "rendering", 0, 1)
        array = evaluator.frame(frame)
        if _is_cancelled(cancelled):
            raise InterruptedError("Render cancelled")
        _atomic_png(array, destination, overwrite)
        _progress(progress, "finished", 1, 1)
        return RenderResult(
            path=destination,
            kind="still",
            frames=1,
            width=evaluator.width,
            height=evaluator.height,
            fps=evaluator.fps,
            alpha=transparent,
            codec="png",
            bytes=destination.stat().st_size,
            warnings=tuple(evaluator.warnings),
        )


def render_frames(
    scene: Scene,
    output_dir: Path | str,
    *,
    props: dict[str, Any] | None = None,
    start: int = 0,
    end: int | None = None,
    pattern: str = DEFAULT_FRAME_PATTERN,
    root: Path | str = ".",
    width: int | None = None,
    height: int | None = None,
    transparent: bool = False,
    overwrite: bool = False,
    cancelled: Any = None,
    progress=None,
) -> RenderResult:
    """Render a half-open frame range to numbered RGBA PNG files."""
    directory = Path(output_dir).resolve()
    if directory.exists() and not directory.is_dir():
        raise IsADirectoryError(f"Frame sequence output is not a directory: {directory}")
    resolved_props = resolve_props(scene, props)
    created_directory = not directory.exists()
    with SceneEvaluator(
        scene,
        props=resolved_props,
        root=root,
        width=width,
        height=height,
        transparent=transparent,
        cancelled=cancelled,
    ) as evaluator:
        evaluator.validate_assets()
        final = evaluator.duration if end is None else int(end)
        first = int(start)
        if first < 0 or final <= first or final > evaluator.duration:
            raise ValueError(
                f"Frame range [{first}, {final}) must be nonempty inside [0, {evaluator.duration})"
            )
        if not directory.exists():
            directory.mkdir(parents=True, exist_ok=True)
        targets: list[tuple[int, Path]] = []
        try:
            for frame in range(first, final):
                name = pattern.format(frame)
                target = directory / name
                if "/" in name or "\\" in name:
                    raise ValueError("Frame filename pattern must not contain path separators")
                if target.exists() and not overwrite:
                    raise FileExistsError(f"Output already exists: {target}")
                targets.append((frame, target))
        except BaseException:
            if created_directory and directory.exists() and not any(directory.iterdir()):
                directory.rmdir()
            raise
        total = final - first
        written: list[Path] = []
        try:
            for index, (frame, target) in enumerate(targets, 1):
                if _is_cancelled(cancelled):
                    raise InterruptedError("Render cancelled")
                array = evaluator.frame(frame)
                _atomic_png(array, target, overwrite)
                written.append(target)
                _progress(progress, "rendering", index, total)
            _progress(progress, "finished", total, total)
            return RenderResult(
                path=directory,
                kind="frames",
                frames=total,
                width=evaluator.width,
                height=evaluator.height,
                fps=evaluator.fps,
                alpha=transparent,
                codec="png",
                bytes=sum(item.stat().st_size for item in written),
                files=tuple(str(item) for item in written),
                warnings=tuple(evaluator.warnings),
            )
        except BaseException:
            for item in written:
                if item.exists():
                    item.unlink()
            if created_directory and directory.exists() and not any(directory.iterdir()):
                directory.rmdir()
            raise


def render_audio(
    scene: Scene,
    output: Path | str,
    *,
    props: dict[str, Any] | None = None,
    root: Path | str = ".",
    codec: str = "pcm_s16le",
    overwrite: bool = False,
    cancelled: Any = None,
    progress=None,
) -> RenderResult:
    """Render the compiled scene audio bus to a WAV file via the sound graph."""
    destination = _check_output(Path(output), overwrite)
    root_path = Path(root).resolve()
    resolved = resolve_props(scene, props)
    compiled = compile_scene(
        scene,
        props=resolved,
        root=root_path,
        include_visual=False,
        include_audio=True,
        cancelled=cancelled,
    )
    _progress(progress, "rendering", 0, 1)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(temporary) / "audio.wav"
        _run_audio_project(compiled, root_path, staged, codec=codec, cancelled=cancelled)
        if _is_cancelled(cancelled):
            raise InterruptedError("Render cancelled")
        final = Path(temporary) / "deliver.wav"
        os.replace(staged, final)
        _install(final, destination, overwrite)
    _progress(progress, "finished", 1, 1)
    sequence = compiled.project.sequence(compiled.sequence)
    warnings = tuple(dict.fromkeys((*compiled.warnings,)))
    return RenderResult(
        path=destination,
        kind="audio",
        frames=sequence.duration_frames,
        width=sequence.width,
        height=sequence.height,
        fps=sequence.fps,
        alpha=False,
        codec=codec,
        bytes=destination.stat().st_size,
        warnings=warnings,
        report=compiled.report(),
    )


class _CancelFlag:
    def __init__(self, source: Any):
        self.source = source

    def is_set(self) -> bool:
        return _is_cancelled(self.source)


def render_video(
    scene: Scene,
    output: Path | str,
    *,
    props: dict[str, Any] | None = None,
    root: Path | str = ".",
    mux_audio: bool = True,
    preview: bool = False,
    overwrite: bool = False,
    cancelled: Any = None,
    progress=None,
) -> RenderResult:
    """Compile the scene and render an MP4 through the existing project pipeline."""
    destination = _check_output(Path(output), overwrite)
    root_path = Path(root).resolve()
    resolved = resolve_props(scene, props)
    compiled = compile_scene(
        scene,
        props=resolved,
        root=root_path,
        include_visual=True,
        include_audio=mux_audio,
        cancelled=cancelled,
    )
    plan_report: dict[str, Any] = {}
    if mux_audio:
        render_project(
            compiled.project,
            compiled.sequence,
            destination,
            root=root_path,
            preview=preview,
            overwrite=overwrite,
            cancelled=_CancelFlag(cancelled) if cancelled is not None else None,
            progress=progress,
        )
        kind = "muxed"
        codec = "h264"
    else:
        with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
            intermediate = Path(temporary) / "video_only_source.mp4"
            final = Path(temporary) / "video_only.mp4"
            plan_report["mux"] = dict(
                render_project(
                    compiled.project,
                    compiled.sequence,
                    intermediate,
                    root=root_path,
                    preview=preview,
                    overwrite=False,
                    cancelled=_CancelFlag(cancelled) if cancelled is not None else None,
                    progress=progress,
                ).model_dump()
            )
            _progress(progress, "finalizing", 0, 1)
            args = [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(intermediate),
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-an",
                str(final),
            ]
            with tempfile.TemporaryFile() as log:
                proc = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log
                )
                _wait_process(proc, cancelled, log)
            _install(final, destination, overwrite)
            _progress(progress, "finalizing", 1, 1)
        kind = "video"
        codec = "h264"
    _progress(progress, "finished", compiled.project.sequence(compiled.sequence).duration_frames, compiled.project.sequence(compiled.sequence).duration_frames)
    sequence = compiled.project.sequence(compiled.sequence)
    return RenderResult(
        path=destination,
        kind=kind,
        frames=sequence.duration_frames,
        width=sequence.width,
        height=sequence.height,
        fps=sequence.fps,
        alpha=False,
        codec=codec,
        bytes=destination.stat().st_size,
        warnings=compiled.warnings,
        report={"compile": compiled.report(), "plan": plan_report},
    )


def render_overlay(
    scene: Scene,
    output: Path | str,
    *,
    props: dict[str, Any] | None = None,
    start: int = 0,
    end: int | None = None,
    root: Path | str = ".",
    width: int | None = None,
    height: int | None = None,
    transparent: bool = True,
    codec: str = "prores4444",
    codec_options: dict[str, str] | None = None,
    with_audio: bool = False,
    overwrite: bool = False,
    cancelled: Any = None,
    progress=None,
) -> RenderResult:
    """Render RGBA video with alpha through FFmpeg encoders."""
    destination = _check_output(Path(output), overwrite)
    codec_args, default_suffix = _codec_settings(codec, codec_options)
    suffix = destination.suffix or default_suffix
    resolved_props = resolve_props(scene, props)
    root_path = Path(root).resolve()
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        work = Path(temporary)
        video_path = work / f"video{suffix}"
        with SceneEvaluator(
            scene,
            props=resolved_props,
            root=root_path,
            width=width,
            height=height,
            transparent=transparent,
            cancelled=cancelled,
        ) as evaluator:
            evaluator.validate_assets()
            final = evaluator.duration if end is None else int(end)
            first = int(start)
            if first < 0 or final <= first or final > evaluator.duration:
                raise ValueError(
                    f"Frame range [{first}, {final}) must be nonempty inside [0, {evaluator.duration})"
                )
            args = [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgba",
                "-s",
                f"{evaluator.width}x{evaluator.height}",
                "-r",
                str(evaluator.fps),
                "-i",
                "-",
                "-an",
                *codec_args,
                str(video_path),
            ]
            total = final - first
            with tempfile.TemporaryFile() as log:
                proc = subprocess.Popen(
                    args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log
                )
                assert proc.stdin is not None
                try:
                    for index, frame in enumerate(range(first, final), 1):
                        if _is_cancelled(cancelled):
                            raise InterruptedError("Render cancelled")
                        array = evaluator.frame(frame)
                        proc.stdin.write(np.ascontiguousarray(array).tobytes())
                        _progress(progress, "rendering", index, total)
                    proc.stdin.close()
                    _wait_process(proc, cancelled, log)
                except BaseException:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    raise
            if with_audio:
                audio_compiled = compile_scene(
                    scene,
                    props=resolved_props,
                    root=root_path,
                    include_visual=False,
                    include_audio=True,
                    cancelled=cancelled,
                )
                wav_path = work / "audio.wav"
                _run_audio_project(
                    audio_compiled, root_path, wav_path, cancelled=cancelled
                )
                muxed_path = work / f"muxed{suffix}"
                audio_codec = "aac" if suffix.lower() in (".mp4", ".m4v", ".webm") else "pcm_s16le"
                mux_args = [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(video_path),
                    "-i",
                    str(wav_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    "-c:a",
                    audio_codec,
                    str(muxed_path),
                ]
                with tempfile.TemporaryFile() as log:
                    mux_proc = subprocess.Popen(
                        mux_args,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=log,
                    )
                    _wait_process(mux_proc, cancelled, log)
                delivered = work / f"deliver{suffix}"
                os.replace(muxed_path, delivered)
                source_for_install = delivered
            else:
                source_for_install = video_path
            if _is_cancelled(cancelled):
                raise InterruptedError("Render cancelled")
            _install(source_for_install, destination, overwrite)
            warnings = tuple(evaluator.warnings)
            if with_audio:
                warnings = tuple(dict.fromkeys((*warnings, *audio_compiled.warnings)))
            _progress(progress, "finished", total, total)
            return RenderResult(
                path=destination,
                kind="overlay",
                frames=total,
                width=evaluator.width,
                height=evaluator.height,
                fps=evaluator.fps,
                alpha=transparent,
                codec=codec,
                bytes=destination.stat().st_size,
                warnings=warnings,
            )


def _preview_scope_key(scene: Scene, root_cache_key: str) -> str:
    """Include scene content so patches never reuse stale preview frames."""
    digest = hashlib.sha256(canonical_scene_json(scene).encode()).hexdigest()[:16]
    return f"{root_cache_key}-{digest}"


class ScenePreview:
    """Interactive frame preview with prop updates, looping and disk caching."""

    def __init__(
        self,
        scene: Scene,
        *,
        props: dict[str, Any] | None = None,
        root: Path | str = ".",
        width: int | None = None,
        height: int | None = None,
        transparent: bool = False,
        cache: bool = True,
        cancelled: Any = None,
    ):
        self.scene = scene
        self.root = Path(root).resolve()
        self._width_override = width
        self._height_override = height
        self.transparent = transparent
        self.cache = cache
        self.evaluator = SceneEvaluator(
            scene,
            props=props,
            root=self.root,
            width=width,
            height=height,
            transparent=transparent,
            cancelled=cancelled,
        )
        self.props = dict(self.evaluator.props)
        self.metadata = self.evaluator.metadata
        self.duration = self.evaluator.duration
        self.fps = self.evaluator.fps
        self.width = self.evaluator.width
        self.height = self.evaluator.height
        self.warnings = self.evaluator.warnings
        self._cache_root = self.root / ".osc" / "scene-preview"
        self._scope_key = _preview_scope_key(scene, self.evaluator._root_scope.cache_key)

    def _cache_path(self, frame: int) -> Path:
        return (
            self._cache_root
            / self.scene.id
            / self._scope_key
            / f"{self.width}x{self.height}-{'rgba' if self.transparent else 'rgb'}"
            / f"frame_{frame:06d}.png"
        )

    def frame(self, frame: int = 0) -> np.ndarray:
        """Return one RGBA preview frame, reusing the disk cache when possible."""
        if isinstance(frame, bool) or not isinstance(frame, (int, float)):
            raise ValueError("Preview frames must be finite numbers")
        if isinstance(frame, int) and self.cache:
            path = self._cache_path(frame)
            if path.is_file():
                try:
                    with Image.open(path) as image:
                        if image.size == (self.width, self.height):
                            return np.asarray(image.convert("RGBA")).copy()
                except OSError:
                    pass
        array = self.evaluator.frame(frame)
        if isinstance(frame, int) and self.cache:
            path = self._cache_path(frame)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.parent / f".tmp-{uuid.uuid4().hex}.png"
            try:
                Image.fromarray(array, "RGBA").save(temporary, format="PNG")
                os.replace(temporary, path)
            finally:
                if temporary.exists():
                    temporary.unlink()
        return array

    def update_props(self, overrides: dict[str, Any]) -> ScenePreview:
        """Merge declared prop overrides and rebuild the evaluator state."""
        if not isinstance(overrides, dict):
            raise ValueError("Prop updates must be a JSON object")
        merged = {**self.props, **overrides}
        resolved = resolve_props(self.scene, merged)
        previous = self.evaluator
        static_cache = previous.static_cache
        self.evaluator = SceneEvaluator(
            self.scene,
            props=resolved,
            root=self.root,
            width=self._width_override,
            height=self._height_override,
            transparent=self.transparent,
            cancelled=previous.cancelled,
            static_cache=static_cache,
        )
        previous.close()
        self.props = dict(self.evaluator.props)
        self.metadata = self.evaluator.metadata
        self.duration = self.evaluator.duration
        self.fps = self.evaluator.fps
        self.width = self.evaluator.width
        self.height = self.evaluator.height
        self.warnings = self.evaluator.warnings
        self._scope_key = _preview_scope_key(
            self.scene, self.evaluator._root_scope.cache_key
        )
        return self

    set_props = update_props

    def clear_cache(self) -> None:
        directory = self._cache_root / self.scene.id / self._scope_key
        if directory.is_dir():
            for item in sorted(directory.rglob("*"), reverse=True):
                if item.is_file():
                    item.unlink()
                elif item.is_dir():
                    item.rmdir()
            if directory.exists():
                directory.rmdir()

    def iter_frames(
        self,
        *,
        start: int = 0,
        end: int | None = None,
        loop: bool = False,
        times: int = 1,
    ) -> Iterator[np.ndarray]:
        final = self.duration if end is None else int(end)
        first = int(start)
        if first < 0 or final <= first or final > self.duration:
            raise ValueError(
                f"Preview range [{first}, {final}) must be nonempty inside [0, {self.duration})"
            )
        repeats = int(times) if loop else 1
        if repeats < 1:
            raise ValueError("Preview loop count must be positive")
        for _ in range(repeats):
            for frame in range(first, final):
                yield self.frame(frame)

    def loop(self, *, start: int = 0, end: int | None = None, times: int = 1):
        return self.iter_frames(start=start, end=end, loop=True, times=times)

    def close(self) -> None:
        self.evaluator.close()

    def __enter__(self) -> ScenePreview:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
