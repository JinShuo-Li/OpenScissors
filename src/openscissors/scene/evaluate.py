"""Deterministic frame evaluation for native OpenScissors scenes."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from ..animation import ease
from ..colors import rgba
from ..effects import Picture
from ..layers import rasterize
from ..model import Asset
from .anim import (
    evaluate_color,
    evaluate_number,
    evaluate_picture,
    mix_seed,
    value_is_static,
)
from .media import MediaCache
from .raster import (
    _place_image,
    composite_rgba,
    render_captions_content,
    render_chart_content,
    render_ellipse_content,
    render_image_content,
    render_particles_content,
    render_path_content,
    render_rect_content,
    render_solid_content,
    render_spectrum_content,
    render_svg_content,
    render_text_content,
    render_video_content,
    render_waveform_content,
    transition_rgba,
)
from .schema import (
    MAX_NESTING,
    AnimatedImageLayer,
    AudioLayer,
    CaptionsLayer,
    CardLayer,
    ChartLayer,
    EllipseLayer,
    FreezeLayer,
    GroupLayer,
    ImageLayer,
    Layer,
    LoopLayer,
    PathLayer,
    RectLayer,
    ResolvedMetadata,
    Scene,
    SceneLayer,
    SequenceLayer,
    SeriesLayer,
    SimulationCheckpoint,
    SimulationLayer,
    SolidLayer,
    SpectrumLayer,
    SvgLayer,
    TextLayer,
    TimeRemapLayer,
    TransitionSeriesLayer,
    VideoLayer,
    WaveformLayer,
    _walk_layers,
    effective_metadata,
    resolve_props,
)

EPSILON = 1e-9


class SceneEvaluationError(ValueError):
    """A scene cannot be evaluated at the requested frame or configuration."""


@dataclass
class Scope:
    """Resolved props and asset namespace for one scene in a nesting tree."""

    scene: Scene
    props: dict[str, Any]
    metadata: ResolvedMetadata
    assets: dict[str, Any]
    path: tuple[str, ...]
    cache_key: str


@dataclass
class RenderContext:
    """Resolution, timing, cache and diagnostic state shared by a render."""

    width: int
    height: int
    fps: Fraction
    seed: int
    root: Path
    cache: MediaCache
    static_cache: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    warning_keys: set[str] = field(default_factory=set)
    cancelled: Any = None
    depth: int = 0

    def check_cancel(self) -> None:
        if _is_cancelled(self.cancelled):
            raise InterruptedError("Scene render cancelled")

    def warn_once(self, key: str, message: str) -> None:
        if key not in self.warning_keys:
            self.warning_keys.add(key)
            self.warnings.append(message)

    def child(
        self, *, width: int, height: int, fps: Fraction, seed: int
    ) -> RenderContext:
        if self.depth + 1 > MAX_NESTING:
            raise SceneEvaluationError(
                f"Scene nesting exceeds the maximum depth of {MAX_NESTING}"
            )
        return RenderContext(
            width=width,
            height=height,
            fps=fps,
            seed=seed,
            root=self.root,
            cache=self.cache,
            static_cache=self.static_cache,
            warnings=self.warnings,
            warning_keys=self.warning_keys,
            cancelled=self.cancelled,
            depth=self.depth + 1,
        )


def _is_cancelled(cancelled: Any) -> bool:
    if cancelled is None:
        return False
    if callable(cancelled):
        return bool(cancelled())
    is_set = getattr(cancelled, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(cancelled)


def seed_for(base_seed: int, layer_id: str) -> int:
    """Derive a stable 31-bit seed for one layer from its scene seed."""
    digest = hashlib.sha256(f"{base_seed}:{layer_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def _hash_unit(seed: int, index: int, tag: str) -> float:
    digest = hashlib.sha256(f"{seed}:{index}:{tag}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _initial_particles(layer: SimulationLayer, seed: int) -> tuple[tuple[float, float, float, float], ...]:
    radius = layer.radius
    span = max(0.0, 1.0 - 2.0 * radius)
    particles = []
    for index in range(layer.count):
        x = radius + span * (0.05 + 0.90 * _hash_unit(seed, index, "x"))
        y = radius + span * (0.10 + 0.55 * _hash_unit(seed, index, "y"))
        vx = (_hash_unit(seed, index, "vx") * 2.0 - 1.0) * 0.65
        vy = (_hash_unit(seed, index, "vy") * 2.0 - 1.0) * 0.25
        particles.append((x, y, vx, vy))
    return tuple(particles)


def _advance_particles(
    particles: tuple[tuple[float, float, float, float], ...],
    layer: SimulationLayer,
    steps: int,
    fps: Fraction,
) -> tuple[tuple[float, float, float, float], ...]:
    if steps <= 0:
        return particles
    array = np.asarray(particles, dtype=np.float64).reshape(-1, 4)
    if array.size == 0:
        return particles
    dt = 1.0 / (float(fps) * 2.0)
    gravity = float(layer.gravity)
    restitution = float(layer.restitution)
    low = float(layer.radius)
    high = max(low, 1.0 - low)
    for _ in range(steps):
        array[:, 3] += gravity * dt
        array[:, 0] += array[:, 2] * dt
        array[:, 1] += array[:, 3] * dt
        mask = array[:, 0] < low
        array[mask, 0] = low
        array[mask, 2] = np.abs(array[mask, 2]) * restitution
        mask = array[:, 0] > high
        array[mask, 0] = high
        array[mask, 2] = -np.abs(array[mask, 2]) * restitution
        mask = array[:, 1] < low
        array[mask, 1] = low
        array[mask, 3] = np.abs(array[mask, 3]) * restitution
        mask = array[:, 1] > high
        array[mask, 1] = high
        array[mask, 3] = -np.abs(array[mask, 3]) * restitution
    return tuple(
        (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
        for row in array
    )


def simulation_config_digest(layer: SimulationLayer, fps: Fraction) -> str:
    """Digest of the physics and visual configuration of a simulation layer."""
    payload = {
        "version": 1,
        "fps": str(Fraction(fps)),
        "seed": layer.seed,
        "count": layer.count,
        "gravity": layer.gravity,
        "restitution": layer.restitution,
        "radius": layer.radius,
        "color": layer.model_dump(mode="json")["color"],
        "colors": layer.model_dump(mode="json")["colors"],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def resolve_simulation_state(
    layer: SimulationLayer,
    content_frame: float,
    fps: Fraction,
    layer_seed: int,
) -> tuple[tuple[float, float, float, float], ...]:
    """Return deterministic particle state at a layer content frame.

    A checkpoint is validated against the current configuration digest before
    use. A fresh simulation warms up for its declared ``preroll`` frames before
    content frame zero and advances at two fixed substeps per frame.
    """
    digest = simulation_config_digest(layer, fps)
    physics_seed = mix_seed(layer_seed, layer.seed)
    if layer.checkpoint is not None:
        checkpoint = layer.checkpoint
        if checkpoint.config_digest != digest:
            raise SceneEvaluationError(
                f"Simulation layer {layer.id} checkpoint is stale; "
                "configuration changed and requires a re-capture"
            )
        if content_frame < checkpoint.frame - EPSILON:
            raise SceneEvaluationError(
                f"Simulation layer {layer.id} checkpoint frame "
                f"{checkpoint.frame} is after requested frame {content_frame:g}"
            )
        base = tuple(
            (item.x, item.y, item.vx, item.vy) for item in checkpoint.state
        )
        steps = max(0, round((content_frame - checkpoint.frame) * 2.0))
        return _advance_particles(base, layer, steps, fps)
    preroll = layer.preroll or 0
    if content_frame < -EPSILON:
        raise SceneEvaluationError(
            f"Simulation layer {layer.id} cannot evaluate negative frame {content_frame:g}"
        )
    initial = _initial_particles(layer, physics_seed)
    steps = max(0, round((preroll + content_frame) * 2.0))
    return _advance_particles(initial, layer, steps, fps)


def capture_simulation_checkpoint(
    layer: SimulationLayer,
    frame: int,
    fps: Fraction,
    *,
    scene_seed: int = 0,
    layer_seed: int | None = None,
) -> SimulationCheckpoint:
    """Capture a durable checkpoint at a content frame for reuse in renders."""
    from .schema import ParticleState

    if frame < 0:
        raise ValueError("Simulation checkpoint frame must be non-negative")
    effective = layer_seed if layer_seed is not None else seed_for(scene_seed, layer.id)
    state = resolve_simulation_state(layer, float(frame), fps, effective)
    return SimulationCheckpoint(
        frame=int(frame),
        state=tuple(
            ParticleState(x=x, y=y, vx=vx, vy=vy) for x, y, vx, vy in state
        ),
        config_digest=simulation_config_digest(layer, fps),
    )


def layer_active(layer: Layer, parent_frame: float) -> bool:
    """Half-open active interval test using the layer's parent clock."""
    if not layer.enabled:
        return False
    local = parent_frame - layer.from_frame
    if local < -EPSILON:
        return False
    if layer.duration_in_frames is not None and local >= layer.duration_in_frames - EPSILON:
        return False
    if isinstance(layer, LoopLayer) and layer.times is not None:
        limit = layer.loop_duration_in_frames * layer.times
        if local >= limit - EPSILON:
            return False
    return True


def content_is_static(layer: Layer) -> bool:
    """True when a leaf's raster content is independent of scene frame/time."""
    if isinstance(layer, SolidLayer):
        return value_is_static(layer.color)
    if isinstance(layer, (RectLayer, EllipseLayer)):
        return value_is_static(layer.fill) and value_is_static(layer.stroke)
    if isinstance(layer, PathLayer):
        return (
            value_is_static(layer.fill)
            and value_is_static(layer.stroke)
            and value_is_static(layer.trim_start)
            and value_is_static(layer.trim_end)
        )
    if isinstance(layer, SvgLayer):
        return True
    if isinstance(layer, CardLayer):
        return True
    if isinstance(layer, TextLayer):
        return value_is_static(layer.color)
    if isinstance(layer, ChartLayer):
        return value_is_static(layer.progress)
    if isinstance(layer, WaveformLayer):
        return layer.mode == "full" and value_is_static(layer.color)
    if isinstance(layer, (ImageLayer,)):
        return True
    if isinstance(layer, CaptionsLayer):
        return False
    if isinstance(layer, (AnimatedImageLayer, VideoLayer, SpectrumLayer, SimulationLayer)):
        return False
    if isinstance(layer, AudioLayer):
        return True
    return False


def _make_scope(
    scene: Scene,
    overrides: dict[str, Any] | None,
    path: tuple[str, ...],
) -> Scope:
    props = resolve_props(scene, overrides)
    metadata = effective_metadata(scene, props)
    assets = {asset.id: asset for asset in scene.assets}
    key_payload = {
        "path": path,
        "props": props,
        "width": metadata.width,
        "height": metadata.height,
        "fps": str(metadata.fps),
        "seed": metadata.seed,
    }
    digest = hashlib.sha256(
        json.dumps(key_payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()[:24]
    return Scope(
        scene=scene,
        props=props,
        metadata=metadata,
        assets=assets,
        path=path,
        cache_key=digest,
    )


def _render_leaf_content(
    layer: Layer,
    *,
    ctx: RenderContext,
    scope: Scope,
    content_frame: float,
    layer_seed: int,
) -> np.ndarray:
    width = ctx.width
    height = ctx.height
    if isinstance(layer, SolidLayer):
        return render_solid_content(
            layer, width=width, height=height, frame=content_frame, fps=ctx.fps, seed=layer_seed
        )
    if isinstance(layer, RectLayer):
        return render_rect_content(
            layer, width=width, height=height, frame=content_frame, fps=ctx.fps, seed=layer_seed
        )
    if isinstance(layer, EllipseLayer):
        return render_ellipse_content(
            layer, width=width, height=height, frame=content_frame, fps=ctx.fps, seed=layer_seed
        )
    if isinstance(layer, PathLayer):
        return render_path_content(
            layer, width=width, height=height, frame=content_frame, fps=ctx.fps, seed=layer_seed
        )
    if isinstance(layer, SvgLayer):
        return render_svg_content(layer, width=width, height=height)
    if isinstance(layer, CardLayer):
        asset = Asset(id=layer.id, kind="card", card=layer.card)
        return rasterize(asset, width, height, ctx.root).copy()
    if isinstance(layer, TextLayer):
        return render_text_content(
            layer,
            width=width,
            height=height,
            root=ctx.root,
            frame=content_frame,
            fps=ctx.fps,
            seed=layer_seed,
            props=scope.props,
        )
    if isinstance(layer, ImageLayer):
        asset = scope.assets[layer.asset]
        return render_image_content(
            layer,
            asset,
            width=width,
            height=height,
            root=ctx.root,
            cache=ctx.cache,
            frame=content_frame,
            fps=ctx.fps,
            props=scope.props,
        )
    if isinstance(layer, AnimatedImageLayer):
        asset = scope.assets[layer.asset]
        return render_image_content(
            layer,
            asset,
            width=width,
            height=height,
            root=ctx.root,
            cache=ctx.cache,
            frame=content_frame,
            fps=ctx.fps,
            props=scope.props,
        )
    if isinstance(layer, VideoLayer):
        asset = scope.assets[layer.asset]
        return render_video_content(
            layer,
            asset,
            width=width,
            height=height,
            root=ctx.root,
            cache=ctx.cache,
            frame=content_frame,
            fps=ctx.fps,
            props=scope.props,
        )
    if isinstance(layer, ChartLayer):
        return render_chart_content(
            layer,
            width=width,
            height=height,
            root=ctx.root,
            frame=content_frame,
            fps=ctx.fps,
            seed=layer_seed,
            props=scope.props,
        )
    if isinstance(layer, WaveformLayer):
        return render_waveform_content(
            layer,
            width=width,
            height=height,
            root=ctx.root,
            cache=ctx.cache,
            frame=content_frame,
            fps=ctx.fps,
            seed=layer_seed,
            assets=scope.assets,
        )
    if isinstance(layer, SpectrumLayer):
        return render_spectrum_content(
            layer,
            width=width,
            height=height,
            root=ctx.root,
            cache=ctx.cache,
            frame=content_frame,
            fps=ctx.fps,
            seed=layer_seed,
            assets=scope.assets,
        )
    if isinstance(layer, SimulationLayer):
        state = resolve_simulation_state(layer, content_frame, ctx.fps, layer_seed)
        if layer.colors:
            colors = tuple(rgba(item) for item in layer.colors)
        else:
            colors = (rgba(evaluate_color(layer.color, content_frame, ctx.fps, layer_seed)),)
        return render_particles_content(
            tuple((item[0], item[1]) for item in state),
            width=width,
            height=height,
            radius=layer.radius,
            colors=colors,
        )
    raise SceneEvaluationError(f"Unsupported scene leaf layer: {layer.kind}")


def _cached_leaf_content(
    layer: Layer,
    *,
    ctx: RenderContext,
    scope: Scope,
    content_frame: float,
    layer_seed: int,
) -> np.ndarray:
    if content_is_static(layer):
        key = (scope.cache_key, layer.id, ctx.width, ctx.height)
        cached = ctx.static_cache.get(key)
        if cached is not None:
            return cached
        content = _render_leaf_content(
            layer,
            ctx=ctx,
            scope=scope,
            content_frame=content_frame,
            layer_seed=layer_seed,
        )
        ctx.static_cache[key] = content
        return content
    return _render_leaf_content(
        layer,
        ctx=ctx,
        scope=scope,
        content_frame=content_frame,
        layer_seed=layer_seed,
    )


def _render_nested(
    layer: SceneLayer,
    base: np.ndarray,
    content_frame: float,
    ctx: RenderContext,
    parent_scope: Scope,
) -> np.ndarray:
    nested = layer.scene
    child_scope = _make_scope(
        nested,
        layer.props,
        (*parent_scope.path, f"{layer.id}>{nested.id}"),
    )
    child_meta = child_scope.metadata
    seconds = content_frame / float(ctx.fps)
    child_frame = seconds * float(child_meta.fps)
    if child_frame < -EPSILON or child_frame >= child_meta.duration_in_frames - EPSILON:
        ctx.warn_once(
            f"nested-range:{parent_scope.cache_key}:{layer.id}",
            f"Nested scene {nested.id} in layer {layer.id} is outside its "
            f"duration at frame {content_frame:g}",
        )
        return base
    child_ctx = ctx.child(
        width=child_meta.width, height=child_meta.height, fps=child_meta.fps, seed=child_meta.seed
    )
    child_canvas = _render_scene_canvas(
        child_scope, max(0.0, child_frame), child_ctx, transparent=False
    )
    placed = _place_image(
        np.zeros((ctx.height, ctx.width, 4), dtype=np.uint8),
        child_canvas,
        width=ctx.width,
        height=ctx.height,
        box=layer.box,
        fit=layer.fit,
    )
    layer_seed = seed_for(ctx.seed, layer.id)
    picture = evaluate_picture(
        layer.transform,
        layer.mask,
        layer.blend,
        content_frame,
        ctx.fps,
        layer_seed,
    )
    return composite_rgba(base, placed, picture)


def _render_series(
    layer: SeriesLayer,
    base: np.ndarray,
    content_time: float,
    ctx: RenderContext,
    scope: Scope,
) -> np.ndarray:
    cursor = 0
    for item in layer.items:
        end = cursor + item.duration_in_frames
        if cursor - EPSILON <= content_time < end - EPSILON:
            return render_layer(base, item.layer, content_time - cursor, ctx, scope)
        cursor = end
    return base


def _render_transition_series(
    layer: TransitionSeriesLayer,
    base: np.ndarray,
    content_time: float,
    ctx: RenderContext,
    scope: Scope,
) -> np.ndarray:
    starts = layer.starts()
    active: list[tuple[int, float]] = []
    for index, (item, start) in enumerate(zip(layer.items, starts, strict=False)):
        if start - EPSILON <= content_time < start + item.duration_in_frames - EPSILON:
            active.append((index, content_time - start))
    if not active:
        return base
    if len(active) == 1:
        index, local = active[0]
        return render_layer(base, layer.items[index].layer, local, ctx, scope)
    first_index, first_local = active[0]
    second_index, second_local = active[1]
    if second_index != first_index + 1:
        raise SceneEvaluationError("Transition series active items must be adjacent")
    outgoing_entry = layer.items[first_index]
    incoming_entry = layer.items[second_index]
    transition = outgoing_entry.transition
    if transition is None:
        # Without a transition, prefer the later item.
        return render_layer(base, incoming_entry.layer, second_local, ctx, scope)
    empty = np.zeros_like(base)
    outgoing = render_layer(
        empty.copy(), outgoing_entry.layer, first_local, ctx, scope
    )
    incoming = render_layer(
        empty.copy(), incoming_entry.layer, second_local, ctx, scope
    )
    start_second = starts[second_index]
    raw_progress = (content_time - start_second) / float(transition.duration_in_frames)
    eased = ease(max(0.0, min(1.0, raw_progress)), transition.ease)
    blended = transition_rgba(outgoing, incoming, transition, eased)
    return composite_rgba(base, blended, Picture(opacity=1.0))


def render_layer(
    base: np.ndarray,
    layer: Layer,
    parent_frame: float,
    ctx: RenderContext,
    scope: Scope,
) -> np.ndarray:
    """Render one layer tree node over an RGBA canvas."""
    ctx.check_cancel()
    if not layer_active(layer, parent_frame):
        return base
    kind = layer.kind
    local = parent_frame - layer.from_frame
    if isinstance(layer, (GroupLayer,)):
        content_time = local + layer.trim_start
        return render_layers(base, layer.children, content_time, ctx, scope)
    if isinstance(layer, SequenceLayer):
        content_time = local + layer.trim_start
        return render_layers(base, layer.children, content_time, ctx, scope)
    if isinstance(layer, LoopLayer):
        content_time = local + layer.trim_start
        child_frame = content_time % layer.loop_duration_in_frames
        ctx.check_cancel()
        return render_layers(base, layer.children, child_frame, ctx, scope)
    if isinstance(layer, FreezeLayer):
        return render_layers(base, layer.children, float(layer.frame), ctx, scope)
    if isinstance(layer, TimeRemapLayer):
        content_time = local + layer.trim_start
        layer_seed = seed_for(ctx.seed, layer.id)
        mapped = evaluate_number(layer.mapping, content_time, ctx.fps, layer_seed)
        return render_layers(base, layer.children, mapped, ctx, scope)
    if isinstance(layer, SeriesLayer):
        content_time = local + layer.trim_start
        return _render_series(layer, base, content_time, ctx, scope)
    if isinstance(layer, TransitionSeriesLayer):
        content_time = local + layer.trim_start
        return _render_transition_series(layer, base, content_time, ctx, scope)
    if isinstance(layer, SceneLayer):
        content_time = local + layer.trim_start
        return _render_nested(layer, base, content_time, ctx, scope)
    content_time = local + layer.trim_start
    layer_seed = seed_for(ctx.seed, layer.id)
    if isinstance(layer, CaptionsLayer):
        content = render_captions_content(
            layer.cues,
            width=ctx.width,
            height=ctx.height,
            root=ctx.root,
            frame=content_time,
            fps=ctx.fps,
            seed=layer_seed,
        )
        return composite_rgba(base, content, Picture(opacity=1.0))
    if isinstance(layer, AudioLayer):
        return base
    content = _cached_leaf_content(
        layer,
        ctx=ctx,
        scope=scope,
        content_frame=content_time,
        layer_seed=layer_seed,
    )
    picture = evaluate_picture(
        layer.transform,
        layer.mask,
        layer.blend,
        content_time,
        ctx.fps,
        layer_seed,
    )
    if kind == "solid" and picture.opacity >= 1 and picture.mask is None:
        # Fast path still uses the same source-over semantics as the compositor.
        pass
    return composite_rgba(base, content, picture)


def render_layers(
    base: np.ndarray,
    layers: tuple[Layer, ...],
    parent_frame: float,
    ctx: RenderContext,
    scope: Scope,
) -> np.ndarray:
    canvas = base
    for layer in layers:
        canvas = render_layer(canvas, layer, parent_frame, ctx, scope)
    return canvas


def _render_scene_canvas(
    scope: Scope,
    frame: float,
    ctx: RenderContext,
    *,
    transparent: bool,
) -> np.ndarray:
    ctx.check_cancel()
    canvas = np.empty((ctx.height, ctx.width, 4), dtype=np.uint8)
    if transparent:
        canvas[:] = 0
    else:
        canvas[:] = rgba(scope.metadata.background)
    rendered = render_layers(canvas, scope.scene.layers, frame, ctx, scope)
    ctx.check_cancel()
    return rendered


def _validate_scope_assets(
    scope: Scope,
    cache: MediaCache,
    *,
    active_scopes: set[str],
) -> None:
    for layer in _walk_layers(scope.scene.layers):
        if isinstance(
            layer,
            (
                ImageLayer,
                AnimatedImageLayer,
                VideoLayer,
                AudioLayer,
                WaveformLayer,
                SpectrumLayer,
            ),
        ):
            asset = scope.assets.get(layer.asset)
            if asset is None:
                raise SceneEvaluationError(
                    f"Layer {layer.id} references unknown asset {layer.asset}"
                )
            cache.resolve(asset)
        if isinstance(layer, SceneLayer):
            child_scope = _make_scope(layer.scene, layer.props, (*scope.path, f"{layer.id}>{layer.scene.id}"))
            if child_scope.cache_key in active_scopes:
                continue
            active_scopes.add(child_scope.cache_key)
            _validate_scope_assets(child_scope, cache, active_scopes=active_scopes)


class SceneEvaluator:
    """Reusable deterministic frame evaluator for one scene and prop set."""

    def __init__(
        self,
        scene: Scene,
        *,
        props: dict[str, Any] | None = None,
        root: Path | str = ".",
        width: int | None = None,
        height: int | None = None,
        transparent: bool = False,
        cancelled: Any = None,
        warnings: list[str] | None = None,
        static_cache: dict | None = None,
        cache: MediaCache | None = None,
    ):
        self.scene = scene
        self.root = Path(root).resolve()
        self._root_scope = _make_scope(scene, props, (scene.id,))
        self.props = self._root_scope.props
        self.metadata = self._root_scope.metadata
        self.assets = self._root_scope.assets
        self.width = int(width if width is not None else self.metadata.width)
        self.height = int(height if height is not None else self.metadata.height)
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Scene render dimensions must be positive")
        self.duration = self.metadata.duration_in_frames
        self.fps = self.metadata.fps
        self.transparent = transparent
        self._owns_cache = cache is None
        self.cache = cache if cache is not None else MediaCache(self.root)
        self.static_cache = static_cache if static_cache is not None else {}
        self.warnings = warnings if warnings is not None else []
        self.warning_keys: set[str] = set()
        self.cancelled = cancelled

    @property
    def background(self) -> str:
        return self.metadata.background

    def validate_assets(self) -> None:
        """Resolve and fingerprint-check every referenced asset up front."""
        _validate_scope_assets(
            self._root_scope,
            self.cache,
            active_scopes={self._root_scope.cache_key},
        )

    def frame(self, frame: int | float = 0, *, transparent: bool | None = None) -> np.ndarray:
        value = float(frame)
        if not math.isfinite(value):
            raise ValueError("Scene frame must be finite")
        if value < -EPSILON or value >= self.duration - EPSILON:
            raise ValueError(
                f"Frame {frame} is outside scene range [0, {self.duration})"
            )
        ctx = RenderContext(
            width=self.width,
            height=self.height,
            fps=self.fps,
            seed=self.metadata.seed,
            root=self.root,
            cache=self.cache,
            static_cache=self.static_cache,
            warnings=self.warnings,
            warning_keys=self.warning_keys,
            cancelled=self.cancelled,
            depth=0,
        )
        return _render_scene_canvas(
            self._root_scope,
            max(0.0, value),
            ctx,
            transparent=self.transparent if transparent is None else transparent,
        )

    def close(self) -> None:
        if self._owns_cache:
            self.cache.close()

    def __enter__(self) -> SceneEvaluator:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def evaluate_scene_frame(
    scene: Scene,
    frame: int | float = 0,
    *,
    props: dict[str, Any] | None = None,
    root: Path | str = ".",
    width: int | None = None,
    height: int | None = None,
    transparent: bool = False,
    cancelled: Any = None,
    warnings: list[str] | None = None,
    static_cache: dict | None = None,
) -> np.ndarray:
    """Render one scene frame to an RGBA numpy array."""
    with SceneEvaluator(
        scene,
        props=props,
        root=root,
        width=width,
        height=height,
        transparent=transparent,
        cancelled=cancelled,
        warnings=warnings,
        static_cache=static_cache,
    ) as evaluator:
        return evaluator.frame(frame)
