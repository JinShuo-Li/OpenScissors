"""Compile native scenes into ordinary OpenScissors project records.

Every scene layer becomes a normal project asset and timeline clip. Static
leaf content maps to solid, card, or image assets; animated content and complex
containers bake to content-addressed RGBA FFV1 intermediates. Transforms and
masks become Picture keys, captions map to project cues, and audio layers map
to project audio clips.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from ..captions import Cue, Style
from ..colors import normalize, rgba
from ..effects import Key, Mask, Picture
from ..media import probe
from ..model import Asset, Clip, MediaInfo, Project, Sequence, Track
from ..timing import FrameRange
from .anim import evaluate_color, evaluate_transform, value_is_static
from .evaluate import (
    RenderContext,
    SceneEvaluator,
    Scope,
    _cached_leaf_content,
    content_is_static,
    seed_for,
)
from .schema import (
    AudioLayer,
    CaptionsLayer,
    CardLayer,
    FreezeLayer,
    GroupLayer,
    Layer,
    LoopLayer,
    Scene,
    SceneCaption,
    SceneLayer,
    SequenceLayer,
    SeriesLayer,
    SolidLayer,
    TimeRemapLayer,
    TransitionSeriesLayer,
    VideoLayer,
)


@dataclass(frozen=True)
class CompiledLayer:
    """One scene layer's mapping into the compiled project timeline."""

    layer_id: str
    kind: str
    track: str | None
    clip: str | None
    asset: str | None
    span: tuple[int, int] | None
    baked: bool = False
    reason: str = ""


@dataclass
class CompiledScene:
    """Result of compiling a scene to project records and external media."""

    project: Project
    sequence: str = "main"
    layers: tuple[CompiledLayer, ...] = ()
    cues: int = 0
    media_files: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    baked_layers: tuple[str, ...] = ()
    source: Scene | None = None

    def report(self) -> dict[str, Any]:
        return {
            "project_assets": len(self.project.assets),
            "sequence": self.sequence,
            "duration_frames": self.project.sequence(self.sequence).duration_frames,
            "cues": self.cues,
            "media_files": list(self.media_files),
            "layers": [
                {
                    "layer_id": item.layer_id,
                    "kind": item.kind,
                    "track": item.track,
                    "clip": item.clip,
                    "asset": item.asset,
                    "span": list(item.span) if item.span is not None else None,
                    "baked": item.baked,
                    "reason": item.reason,
                }
                for item in self.layers
            ],
            "baked_layers": list(self.baked_layers),
            "warnings": list(self.warnings),
        }


def _opaque_background(value: str) -> str:
    red, green, blue, alpha = rgba(value)
    if alpha == 255:
        return normalize(value)
    return normalize(
        "#" + bytes(round(channel * alpha / 255) for channel in (red, green, blue)).hex()
    )


class _MediaStore:
    """Content-addressed still and RGBA video files below the project root."""

    def __init__(self, root: Path, directory: Path | str):
        self.root = root.resolve()
        base = Path(directory)
        if not base.is_absolute():
            base = self.root / base
        base = base.resolve()
        if not base.is_relative_to(self.root):
            raise ValueError("Baked scene media must live inside the project root")
        self.base = base
        self.files: list[str] = []
        self._created = False

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def ensure(self) -> None:
        if not self._created:
            self.base.mkdir(parents=True, exist_ok=True)
            self._created = True

    def write_png(self, content: np.ndarray, *, key: str = "") -> tuple[str, str]:
        if content.dtype != np.uint8 or content.ndim != 3 or content.shape[2] != 4:
            raise ValueError("Baked scene images must be RGBA uint8 arrays")
        self.ensure()
        image = Image.fromarray(content, "RGBA")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        data = buffer.getvalue()
        digest = hashlib.sha256(data).hexdigest()
        path = self.base / f"{digest}.png"
        if not path.exists():
            temporary = self.base / f".tmp-{uuid.uuid4().hex}.png"
            temporary.write_bytes(data)
            if path.exists():
                temporary.unlink()
            else:
                os.replace(temporary, path)
        relative = self.relative(path)
        if relative not in self.files:
            self.files.append(relative)
        _ = key
        return relative, digest

    def write_video(
        self,
        frames,
        *,
        fps: Fraction,
        width: int,
        height: int,
    ) -> tuple[str, str, int]:
        digest = hashlib.sha256()
        digest.update(f"rgba:{width}x{height}:{Fraction(fps)}:".encode())
        self.ensure()
        temporary = self.base / f".tmp-{uuid.uuid4().hex}.mkv"
        command = [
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
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-an",
            "-c:v",
            "ffv1",
            "-pix_fmt",
            "rgba",
            str(temporary),
        ]
        count = 0
        try:
            with subprocess.Popen(
                command, stdin=subprocess.PIPE, stderr=subprocess.PIPE
            ) as proc:
                assert proc.stdin is not None
                try:
                    for frame in frames:
                        array = np.ascontiguousarray(frame)
                        if array.dtype != np.uint8 or array.shape != (height, width, 4):
                            raise ValueError(
                                "Baked video frame does not match the scene resolution"
                            )
                        data = array.tobytes()
                        digest.update(data)
                        proc.stdin.write(data)
                        count += 1
                except BaseException:
                    proc.kill()
                    raise
                finally:
                    if proc.stdin:
                        proc.stdin.close()
                stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                code = proc.wait()
                if code:
                    raise ValueError(f"Baked RGBA video encoding failed: {stderr[-1000:]}")
            if count == 0:
                raise ValueError("Cannot bake an empty video clip")
            combined = digest.hexdigest()
            final = self.base / f"{combined}.mkv"
            if final.exists():
                temporary.unlink()
            else:
                os.replace(temporary, final)
            relative = self.relative(final)
            if relative not in self.files:
                self.files.append(relative)
            return relative, combined, count
        except BaseException:
            if temporary.exists():
                temporary.unlink()
            raise


def _has_audio(layer: Layer) -> bool:
    if isinstance(layer, AudioLayer):
        return True
    if isinstance(layer, VideoLayer) and layer.play_audio:
        return True
    if isinstance(layer, GroupLayer):
        return any(_has_audio(child) for child in layer.children)
    if isinstance(layer, SequenceLayer):
        return any(_has_audio(child) for child in layer.children)
    if isinstance(layer, LoopLayer):
        return any(_has_audio(child) for child in layer.children)
    if isinstance(layer, FreezeLayer):
        return any(_has_audio(child) for child in layer.children)
    if isinstance(layer, TimeRemapLayer):
        return any(_has_audio(child) for child in layer.children)
    if isinstance(layer, SeriesLayer):
        return any(_has_audio(item.layer) for item in layer.items)
    if isinstance(layer, TransitionSeriesLayer):
        return any(_has_audio(item.layer) for item in layer.items)
    if isinstance(layer, SceneLayer):
        return any(_has_audio(child) for child in layer.scene.layers)
    return False


@dataclass
class _AudioSpec:
    layer: Layer
    kind: str
    start: int
    end: int
    source_in: Fraction
    volume: float = 1.0
    fade_in: int = 0
    fade_out: int = 0


@dataclass
class _Compiler:
    scene: Scene
    evaluator: SceneEvaluator
    root: Path
    media: _MediaStore
    scope: Scope
    ctx: RenderContext
    assets: list[Asset] = field(default_factory=list)
    asset_ids: set[str] = field(default_factory=set)
    tracks: list[Track] = field(default_factory=list)
    track_specs: list[tuple[str, Clip]] = field(default_factory=list)
    report: list[CompiledLayer] = field(default_factory=list)
    cues: list[Cue] = field(default_factory=list)
    styles: list[Style] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    baked: list[str] = field(default_factory=list)
    _clip_index: int = 0
    _track_index: int = 0
    _media_assets: dict[str, str] = field(default_factory=dict)
    _style_ids: dict[str, str] = field(default_factory=dict)

    @property
    def width(self) -> int:
        return self.evaluator.width

    @property
    def height(self) -> int:
        return self.evaluator.height

    @property
    def fps(self) -> Fraction:
        return self.evaluator.fps

    @property
    def duration(self) -> int:
        return self.evaluator.duration

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def _allocate_id(self, prefix: str, preferred: str | None = None) -> str:
        base = preferred or prefix
        if preferred is not None:
            candidate = base
            if candidate not in self.asset_ids:
                self.asset_ids.add(candidate)
                return candidate
            candidate = f"{prefix}_{len(self.asset_ids)}"
            counter = len(self.asset_ids)
            while candidate in self.asset_ids:
                counter += 1
                candidate = f"{prefix}_{counter}"
            self.asset_ids.add(candidate)
            return candidate
        counter = len(self.asset_ids) + 1
        candidate = f"{prefix}{counter}"
        while candidate in self.asset_ids:
            counter += 1
            candidate = f"{prefix}{counter}"
        self.asset_ids.add(candidate)
        return candidate

    def _add_asset(self, asset: Asset) -> Asset:
        self.asset_ids.add(asset.id)
        self.assets.append(asset)
        return asset

    def _next_clip_id(self) -> str:
        self._clip_index += 1
        return f"scene_clip_{self._clip_index:04d}"

    def _next_track_id(self, prefix: str) -> str:
        self._track_index += 1
        return f"{prefix}{self._track_index:04d}"

    def _add_track(self, kind: str, clip: Clip, prefix: str) -> str:
        track_id = self._next_track_id(prefix)
        self.tracks.append(Track(id=track_id, kind=kind, clips=(clip,)))
        return track_id

    def _picture_for(
        self,
        layer: Layer,
        start: int,
        end: int,
        offset: int,
    ) -> Picture:
        if not hasattr(layer, "transform"):
            return Picture()
        seed = seed_for(self.ctx.seed, layer.id)
        transform = layer.transform
        transform_fields = ("x", "y", "scale", "rotation", "opacity")
        dynamic = {
            name: not value_is_static(getattr(transform, name))
            for name in (*transform_fields, "anchor_x", "anchor_y")
        }
        centered_static_anchor = (
            not dynamic["anchor_x"]
            and not dynamic["anchor_y"]
            and isinstance(transform.anchor_x, (int, float))
            and isinstance(transform.anchor_y, (int, float))
            and float(transform.anchor_x) == 0.5
            and float(transform.anchor_y) == 0.5
        )
        pivot_affects_xy = not centered_static_anchor and (
            dynamic["rotation"] or dynamic["scale"]
        )
        effective_dynamic = {
            "x": dynamic["x"] or dynamic["anchor_x"] or pivot_affects_xy,
            "y": dynamic["y"] or dynamic["anchor_y"] or pivot_affects_xy,
            "scale": dynamic["scale"],
            "rotation": dynamic["rotation"],
            "opacity": dynamic["opacity"],
        }

        def effective(values):
            picture_x, picture_y = values.picture_xy()
            return {
                "x": picture_x,
                "y": picture_y,
                "scale": values.scale,
                "rotation": values.rotation,
                "opacity": values.opacity,
            }

        keys: list[Key] = []
        kwargs: dict[str, Any] = {"fit": "contain", "blend": layer.blend}
        if any(effective_dynamic.values()):
            samples = [
                effective(evaluate_transform(transform, root + offset, self.fps, seed))
                for root in range(start, end)
            ]
            for name in transform_fields:
                if effective_dynamic[name]:
                    kwargs[name] = samples[0][name]
                    for relative, values in enumerate(samples):
                        keys.append(
                            Key(
                                channel=name,
                                frame=relative,
                                value=values[name],
                                ease="linear",
                            )
                        )
                else:
                    static_value = effective(
                        evaluate_transform(transform, start + offset, self.fps, seed)
                    )
                    kwargs[name] = static_value[name]
        else:
            values = effective(evaluate_transform(transform, start + offset, self.fps, seed))
            for name in transform_fields:
                kwargs[name] = values[name]
        mask = getattr(layer, "mask", None)
        if mask is not None:
            mask_fields = ("x", "y", "width", "height")
            mask_dynamic = {
                name: not value_is_static(getattr(mask, name)) for name in mask_fields
            }
            first_mask = evaluate_mask_value(mask, start + offset, self.fps, seed)
            if any(mask_dynamic.values()):
                samples = [
                    evaluate_mask_value(mask, root + offset, self.fps, seed)
                    for root in range(start, end)
                ]
                for name, channel in (
                    ("x", "mask_x"),
                    ("y", "mask_y"),
                    ("width", "mask_w"),
                    ("height", "mask_h"),
                ):
                    if mask_dynamic[name]:
                        for relative, values in enumerate(samples):
                            keys.append(
                                Key(
                                    channel=channel,
                                    frame=relative,
                                    value=getattr(values, name),
                                    ease="linear",
                                )
                            )
            kwargs["mask"] = Mask(
                shape=mask.shape,
                x=first_mask.x,
                y=first_mask.y,
                width=first_mask.width,
                height=first_mask.height,
                feather=mask.feather,
                invert=mask.invert,
                action="clip",
            )
        if keys:
            kwargs["keys"] = tuple(keys)
        return Picture(**kwargs)

    def _native_content_asset(self, layer: Layer, content: np.ndarray, start: int, offset: int) -> str | None:
        if isinstance(layer, SolidLayer) and value_is_static(layer.color):
            color = evaluate_color(
                layer.color,
                start + offset,
                self.fps,
                seed_for(self.ctx.seed, layer.id),
            )
            asset_id = self._allocate_id("solid_", f"solid_{layer.id}")
            asset = Asset(id=asset_id, kind="solid", solid=color)
            self._add_asset(asset)
            return asset_id
        if isinstance(layer, CardLayer):
            asset_id = self._allocate_id("card_", f"card_{layer.id}")
            asset = Asset(id=asset_id, kind="card", card=layer.card)
            self._add_asset(asset)
            return asset_id
        return None

    def _asset_for_video(self, frames, *, span: tuple[int, int], layer_id: str) -> str:
        count = span[1] - span[0]
        relative, digest, count = self.media.write_video(
            frames, fps=self.fps, width=self.width, height=self.height
        )
        asset = Asset(
            id=self._allocate_id(f"vid_{layer_id}", f"vid_{layer_id}"),
            kind="media",
            path=relative,
            duration=Fraction(count, 1) / self.fps,
            streams=("video",),
            info=MediaInfo(
                alpha=True,
                width=self.width,
                height=self.height,
                fps=self.fps,
                fingerprint=digest,
            ),
        )
        self._add_asset(asset)
        return asset.id

    def _png_asset(self, content: np.ndarray, layer_id: str) -> str:
        relative, digest = self.media.write_png(
            content, key=f"{self.scope.cache_key}:{layer_id}"
        )
        asset = Asset(
            id=self._allocate_id(f"img_{layer_id}", f"img_{layer_id}"),
            kind="image",
            path=relative,
            streams=("video",),
            info=MediaInfo(
                alpha=True,
                width=int(content.shape[1]),
                height=int(content.shape[0]),
                fingerprint=digest,
            ),
        )
        self._add_asset(asset)
        return asset.id

    def _leaf_content(self, layer: Layer, root_frame: int, offset: int) -> np.ndarray:
        content_time = root_frame + offset
        layer_seed = seed_for(self.ctx.seed, layer.id)
        return _cached_leaf_content(
            layer,
            ctx=self.ctx,
            scope=self.scope,
            content_frame=content_time,
            layer_seed=layer_seed,
        )

    def _compile_leaf(
        self, layer: Layer, span: tuple[int, int], offset: int
    ) -> None:
        start, end = span
        length = end - start
        frozen = content_is_static(layer)
        if frozen:
            content = self._leaf_content(layer, start, offset)
            native_id = self._native_content_asset(layer, content, start, offset)
            if native_id is None:
                asset_id = self._png_asset(content, layer.id)
                baked = True
            else:
                asset_id = native_id
                baked = False
        else:
            if length == 1:
                content = self._leaf_content(layer, start, offset)
                asset_id = self._png_asset(content, layer.id)
            else:
                def frames():
                    for root in range(start, end):
                        yield self._leaf_content(layer, root, offset)

                asset_id = self._asset_for_video(
                    frames(), span=span, layer_id=layer.id
                )
            baked = True
        picture = self._picture_for(layer, start, end, offset)
        clip = Clip(
            id=self._next_clip_id(),
            asset=asset_id,
            span=FrameRange(start=start, end=end),
            source_in=Fraction(0),
            picture=picture,
        )
        track_id = self._add_track("video", clip, "V")
        self.report.append(
            CompiledLayer(
                layer_id=layer.id,
                kind=layer.kind,
                track=track_id,
                clip=clip.id,
                asset=asset_id,
                span=span,
                baked=baked,
                reason="baked content" if baked else "native record",
            )
        )
        if baked:
            self.baked.append(layer.id)

    def _compile_native_captions(
        self, layer: CaptionsLayer, span: tuple[int, int], offset: int
    ) -> bool:
        start, end = span
        for cue in layer.cues:
            if not isinstance(cue.color, str):
                return False
        for cue in layer.cues:
            root_start = max(start, cue.start_frame - offset)
            root_end = min(end, cue.end_frame - offset, self.duration)
            if root_start >= root_end:
                continue
            style = self._style_for(cue)
            self.cues.append(
                Cue(
                    span=FrameRange(start=int(root_start), end=int(root_end)),
                    text=cue.text,
                    style=style,
                    position=(
                        None
                        if cue.position is None
                        else (
                            int(round(cue.position[0] * self.width)),
                            int(round(cue.position[1] * self.height)),
                        )
                    ),
                    fade_ms=(int(cue.fade_ms[0]), int(cue.fade_ms[1])),
                )
            )
        self.report.append(
            CompiledLayer(
                layer_id=layer.id,
                kind="captions",
                track=None,
                clip=None,
                asset=None,
                span=span,
                baked=False,
                reason=f"native cues; caption unit {min(self.width, self.height)}",
            )
        )
        return True

    def _style_for(self, cue: SceneCaption) -> str:
        unit = min(self.width, self.height)
        key_payload = {
            "font": cue.font,
            "font_file": cue.font_file,
            "font_index": cue.font_index,
            "size": max(1, int(round(cue.size * unit))),
            "color": evaluate_color(cue.color, 0, self.fps, 0),
            "weight": cue.weight,
            "italic": cue.italic,
            "underline": cue.underline,
            "strikeout": cue.strikeout,
            "spacing": max(-100.0, min(500.0, float(cue.spacing))),
            "scale_x": cue.scale_x,
            "scale_y": cue.scale_y,
            "angle": cue.angle,
            "outline_color": cue.outline_color,
            "shadow": max(0.0, min(100.0, cue.shadow * unit)),
            "shadow_color": cue.shadow_color,
            "box": cue.box,
            "alignment": cue.alignment,
            "outline": max(0.0, min(30.0, cue.outline * unit)),
            "margin": max(0, int(round(cue.margin * unit))),
        }
        digest = hashlib.sha256(
            json.dumps(key_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:12]
        if digest in self._style_ids:
            return self._style_ids[digest]
        name = f"S{len(self.styles) + 1}_{digest[:6]}"
        style = Style(
            name=name,
            font=cue.font,
            size=key_payload["size"],
            color=key_payload["color"],
            font_file=cue.font_file,
            font_index=cue.font_index,
            weight=cue.weight,
            bold=cue.weight >= 600,
            italic=cue.italic,
            underline=cue.underline,
            strikeout=cue.strikeout,
            spacing=key_payload["spacing"],
            scale_x=cue.scale_x,
            scale_y=cue.scale_y,
            angle=cue.angle,
            outline_color=cue.outline_color,
            shadow=key_payload["shadow"],
            shadow_color=cue.shadow_color,
            box=cue.box,
            alignment=cue.alignment,
            margin=key_payload["margin"],
            margin_x=key_payload["margin"],
            outline=key_payload["outline"],
        )
        self.styles.append(style)
        self._style_ids[digest] = name
        return name

    def _bake_node(
        self,
        layer: Layer,
        shift_parent: int,
        span: tuple[int, int],
        reason: str,
    ) -> None:
        start, end = span
        length = end - start

        def frame_at(root: int) -> np.ndarray:
            base = np.zeros((self.height, self.width, 4), dtype=np.uint8)
            from .evaluate import render_layer

            return render_layer(base, layer, float(root + shift_parent), self.ctx, self.scope)

        if length == 1:
            content = frame_at(start)
            asset_id = self._png_asset(content, layer.id)
        else:
            def frames():
                for root in range(start, end):
                    yield frame_at(root)

            asset_id = self._asset_for_video(frames(), span=span, layer_id=layer.id)
        clip = Clip(
            id=self._next_clip_id(),
            asset=asset_id,
            span=FrameRange(start=start, end=end),
            source_in=Fraction(0),
            picture=Picture(),
        )
        track_id = self._add_track("video", clip, "V")
        self.report.append(
            CompiledLayer(
                layer_id=layer.id,
                kind=layer.kind,
                track=track_id,
                clip=clip.id,
                asset=asset_id,
                span=span,
                baked=True,
                reason=reason,
            )
        )
        self.baked.append(layer.id)

    def _node_span(
        self,
        layer: Layer,
        shift_parent: int,
        span_lo: int,
        span_hi: int,
    ) -> tuple[int, int]:
        start = max(span_lo, 0, layer.from_frame - shift_parent)
        end = min(span_hi, self.duration)
        if layer.duration_in_frames is not None:
            end = min(end, layer.from_frame - shift_parent + layer.duration_in_frames)
        if isinstance(layer, LoopLayer) and layer.times is not None:
            end = min(
                end,
                layer.from_frame
                - shift_parent
                + layer.loop_duration_in_frames * layer.times,
            )
        return start, end

    def compile_visual(
        self,
        layers: tuple[Layer, ...],
        shift_parent: int,
        span_lo: int,
        span_hi: int,
    ) -> None:
        for layer in layers:
            start, end = self._node_span(layer, shift_parent, span_lo, span_hi)
            if start >= end:
                continue
            if isinstance(layer, (GroupLayer, SequenceLayer)):
                shift_child = shift_parent - layer.from_frame + layer.trim_start
                self.compile_visual(layer.children, shift_child, start, end)
                continue
            if isinstance(layer, AudioLayer):
                continue
            if isinstance(layer, CaptionsLayer):
                offset = shift_parent - layer.from_frame + layer.trim_start
                if not self._compile_native_captions(layer, (start, end), offset):
                    self._bake_node(
                        layer,
                        shift_parent,
                        (start, end),
                        "animated caption color requires baked fallback",
                    )
                continue
            if isinstance(
                layer,
                (
                    LoopLayer,
                    FreezeLayer,
                    TimeRemapLayer,
                    SeriesLayer,
                    TransitionSeriesLayer,
                    SceneLayer,
                ),
            ):
                self._bake_node(
                    layer,
                    shift_parent,
                    (start, end),
                    f"{layer.kind} subtree baked to preserve native timing",
                )
                continue
            offset = shift_parent - layer.from_frame + layer.trim_start
            self._compile_leaf(layer, (start, end), offset)

    # ------------------------------------------------------------------
    # Audio compilation

    def _collect_audio(
        self,
        layers: tuple[Layer, ...],
        shift_parent: int,
        span_lo: int,
        span_hi: int,
        specs: list[_AudioSpec],
    ) -> None:
        for layer in layers:
            start, end = self._node_span(layer, shift_parent, span_lo, span_hi)
            if start >= end:
                continue
            if isinstance(layer, (GroupLayer, SequenceLayer)):
                shift_child = shift_parent - layer.from_frame + layer.trim_start
                self._collect_audio(layer.children, shift_child, start, end, specs)
                continue
            if isinstance(layer, AudioLayer):
                offset = shift_parent - layer.from_frame + layer.trim_start
                source_in = layer.source_start + Fraction(start + offset, 1) / self.fps
                specs.append(
                    _AudioSpec(
                        layer=layer,
                        kind="audio",
                        start=start,
                        end=end,
                        source_in=source_in,
                        volume=layer.volume,
                        fade_in=layer.fade_in_frames,
                        fade_out=layer.fade_out_frames,
                    )
                )
                continue
            if isinstance(layer, VideoLayer) and layer.play_audio:
                offset = shift_parent - layer.from_frame + layer.trim_start
                source_in = layer.source_start + Fraction(start + offset, 1) / self.fps
                specs.append(
                    _AudioSpec(
                        layer=layer,
                        kind="video_audio",
                        start=start,
                        end=end,
                        source_in=source_in,
                        volume=layer.volume,
                    )
                )
                continue
            if isinstance(layer, LoopLayer):
                duration = layer.loop_duration_in_frames
                offset_base = shift_parent - layer.from_frame + layer.trim_start
                content_start = start + offset_base
                content_end = end + offset_base
                first = max(0, math.floor(content_start / duration))
                last = max(first, math.ceil(content_end / duration) - 1)
                for iteration in range(first, last + 1):
                    iter_root_start = iteration * duration - offset_base
                    iter_root_end = (iteration + 1) * duration - offset_base
                    child_start = max(start, iter_root_start)
                    child_end = min(end, iter_root_end)
                    if child_start >= child_end:
                        continue
                    shift_child = offset_base - iteration * duration
                    self._collect_audio(
                        layer.children, shift_child, child_start, child_end, specs
                    )
                continue
            if isinstance(layer, SeriesLayer):
                offset_base = shift_parent - layer.from_frame + layer.trim_start
                cursor = 0
                for item in layer.items:
                    item_start = max(start, cursor - offset_base)
                    item_end = min(
                        end, cursor + item.duration_in_frames - offset_base
                    )
                    if item_start < item_end:
                        shift_child = offset_base - cursor
                        self._collect_audio(
                            (item.layer,), shift_child, item_start, item_end, specs
                        )
                    cursor += item.duration_in_frames
                continue
            if isinstance(layer, TransitionSeriesLayer):
                offset_base = shift_parent - layer.from_frame + layer.trim_start
                for item, cursor in zip(layer.items, layer.starts(), strict=False):
                    item_start = max(start, cursor - offset_base)
                    item_end = min(
                        end, cursor + item.duration_in_frames - offset_base
                    )
                    if item_start < item_end:
                        shift_child = offset_base - cursor
                        self._collect_audio(
                            (item.layer,), shift_child, item_start, item_end, specs
                        )
                continue
            if isinstance(layer, FreezeLayer):
                if any(_has_audio(child) for child in layer.children):
                    self._warn(
                        f"FreezeLayer {layer.id} audio is not time-frozen; audio layers underneath were skipped"
                    )
                continue
            if isinstance(layer, TimeRemapLayer):
                if any(_has_audio(child) for child in layer.children):
                    self._warn(
                        f"TimeRemapLayer {layer.id} audio remapping is not compiled; audio layers underneath were skipped"
                    )
                continue
            if isinstance(layer, SceneLayer):
                if any(_has_audio(child) for child in layer.scene.layers):
                    self._warn(
                        f"Nested scene audio under layer {layer.id} is not compiled; nested visuals are baked"
                    )
                continue

    def _ensure_media_asset(self, scene_asset) -> str | None:
        if scene_asset.id in self._media_assets:
            return self._media_assets[scene_asset.id]
        path = self.evaluator.cache.resolve(scene_asset)
        try:
            probed = probe(f"probe_{scene_asset.id}", path)
        except Exception as exc:
            self._warn(f"Cannot probe media asset {scene_asset.id}: {exc}")
            return None
        relative = path.relative_to(self.root).as_posix()
        asset_id = self._allocate_id("media_", f"media_{len(self._media_assets)}_{scene_asset.id}")
        asset = probed.model_copy(update={"id": asset_id, "path": relative})
        self._add_asset(asset)
        self._media_assets[scene_asset.id] = asset_id
        return asset_id

    def compile_audio(self) -> None:
        specs: list[_AudioSpec] = []
        self._collect_audio(self.scene.layers, 0, 0, self.duration, specs)
        for spec in specs:
            layer = spec.layer
            scene_asset = self.scope.assets.get(layer.asset)
            if scene_asset is None:
                self._warn(
                    f"Audio layer {layer.id} references unknown asset {layer.asset}; skipped"
                )
                continue
            asset_id = self._ensure_media_asset(scene_asset)
            if asset_id is None:
                continue
            asset = next(item for item in self.assets if item.id == asset_id)
            if asset.duration is None or "audio" not in asset.streams:
                self._warn(
                    f"Asset {scene_asset.id} has no decodable audio stream for layer {layer.id}"
                )
                continue
            if spec.source_in < 0 or spec.source_in >= asset.duration:
                continue
            available = asset.duration - spec.source_in
            max_frames = math.floor(available * self.fps)
            end = min(spec.end, spec.start + max_frames, self.duration)
            if end <= spec.start:
                continue
            volume = max(0.0, float(spec.volume))
            gain_db = (
                -100.0
                if volume <= 1e-5
                else max(-100.0, min(48.0, 20.0 * math.log10(volume)))
            )
            from ..sound import Mix

            mix = Mix(
                gain_db=gain_db,
                fade_in=max(0, int(spec.fade_in)),
                fade_out=max(0, int(spec.fade_out)),
            )
            clip = Clip(
                id=self._next_clip_id(),
                asset=asset_id,
                span=FrameRange(start=spec.start, end=end),
                source_in=spec.source_in,
                mix=mix,
            )
            track_id = self._add_track("audio", clip, "A")
            self.report.append(
                CompiledLayer(
                    layer_id=layer.id,
                    kind=f"{spec.kind}_audio",
                    track=track_id,
                    clip=clip.id,
                    asset=asset_id,
                    span=(spec.start, end),
                    baked=False,
                    reason="native audio clip",
                )
            )

    def finalize(self) -> CompiledScene:
        if not self.tracks and not self.cues:
            base_asset = Asset(
                id=self._allocate_id("base_", "base_transparent"),
                kind="solid",
                solid="#00000000",
            )
            self._add_asset(base_asset)
            clip = Clip(
                id=self._next_clip_id(),
                asset=base_asset.id,
                span=FrameRange(start=0, end=self.duration),
                source_in=Fraction(0),
            )
            self._add_track("video", clip, "V")
        else:
            ends = [0]
            for track in self.tracks:
                if track.clips:
                    ends.append(track.clips[-1].span.end)
            ends.extend(cue.span.end for cue in self.cues)
            if max(ends) < self.duration:
                base_asset = Asset(
                    id=self._allocate_id("base_", "base_transparent"),
                    kind="solid",
                    solid="#00000000",
                )
                self._add_asset(base_asset)
                clip = Clip(
                    id=self._next_clip_id(),
                    asset=base_asset.id,
                    span=FrameRange(start=0, end=self.duration),
                    source_in=Fraction(0),
                )
                track_id = self._next_track_id("V")
                # Prepend the transparent duration carrier beneath scene artwork.
                self.tracks.insert(
                    0,
                    Track(id=track_id, kind="video", clips=(clip,)),
                )
        styles = tuple(self.styles) if self.styles else (Style(),)
        sequence = Sequence(
            id="main",
            width=self.width,
            height=self.height,
            fps=self.fps,
            background=_opaque_background(self.evaluator.metadata.background),
            tracks=tuple(self.tracks),
            cues=tuple(self.cues),
            styles=styles,
        )
        project = Project(assets=tuple(self.assets), sequences=(sequence,))
        warnings = list(self.warnings)
        for warning in self.evaluator.warnings:
            if warning not in warnings:
                warnings.append(warning)
        return CompiledScene(
            project=project,
            sequence="main",
            layers=tuple(self.report),
            cues=len(self.cues),
            media_files=tuple(self.media.files),
            warnings=tuple(warnings),
            baked_layers=tuple(self.baked),
            source=self.scene,
        )


def evaluate_mask_value(mask, frame: float, fps: Fraction, seed: int):
    """Local wrapper to avoid importing private animation helpers per call."""
    from .anim import evaluate_mask

    return evaluate_mask(mask, frame, fps, seed)


def compile_scene(
    scene: Scene,
    *,
    props: dict[str, Any] | None = None,
    root: Path | str = ".",
    media_dir: Path | str = "motion-media",
    include_visual: bool = True,
    include_audio: bool = True,
    cancelled: Any = None,
    evaluator: SceneEvaluator | None = None,
) -> CompiledScene:
    """Compile a validated scene to ordinary project records and baked media."""
    own_evaluator = evaluator is None
    active = (
        evaluator
        if evaluator is not None
        else SceneEvaluator(
            scene,
            props=props,
            root=root,
            cancelled=cancelled,
        )
    )
    active.validate_assets()
    root_path = active.root
    media = _MediaStore(root_path, media_dir)
    ctx = RenderContext(
        width=active.width,
        height=active.height,
        fps=active.fps,
        seed=active.metadata.seed,
        root=root_path,
        cache=active.cache,
        static_cache=active.static_cache,
        warnings=active.warnings,
        warning_keys=active.warning_keys,
        cancelled=cancelled,
        depth=0,
    )
    compiler = _Compiler(
        scene=scene,
        evaluator=active,
        root=root_path,
        media=media,
        scope=active._root_scope,
        ctx=ctx,
    )
    try:
        if include_visual:
            compiler.compile_visual(scene.layers, 0, 0, active.duration)
        if include_audio:
            compiler.compile_audio()
        return compiler.finalize()
    finally:
        if own_evaluator:
            active.close()
