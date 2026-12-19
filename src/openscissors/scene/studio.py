"""Studio sessions and embeddable players for native scenes."""

from __future__ import annotations

import hashlib
import io
import json
import math
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .evaluate import SceneEvaluator
from .patch import inspect_scene, layer_paths, patch_scene_many
from .render import ScenePreview
from .schema import (
    Scene,
    SceneRegistry,
    SceneSummary,
    canonical_scene_json,
    effective_metadata,
    iter_layers,
    resolve_props,
)

PLAYER_JS = Path(__file__).with_name("sdk") / "player.js"


class EventBus:
    """Small deterministic synchronous event emitter."""

    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable[[dict[str, Any]], None]]] = {}

    def on(self, event: str, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.setdefault(event, []).append(callback)

        def off() -> None:
            self.off(event, callback)

        return off

    def once(self, event: str, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        def wrapper(payload: dict[str, Any]) -> None:
            self.off(event, wrapper)
            callback(payload)

        return self.on(event, wrapper)

    def off(self, event: str, callback: Callable[[dict[str, Any]], None]) -> None:
        listeners = self._listeners.get(event)
        if not listeners:
            return
        try:
            listeners.remove(callback)
        except ValueError:
            return
        if not listeners:
            self._listeners.pop(event, None)

    def emit(self, event: str, **payload: Any) -> dict[str, Any]:
        message = {"type": event, **payload}
        for callback in list(self._listeners.get(event, ())):
            callback(message)
        return message


class ScenePlayer:
    """Controllable preview/playback object for one scene and prop set."""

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
        loop: bool = False,
        name: str = "player",
        cancelled: Any = None,
    ):
        self.scene = scene
        self.name = name
        self.root = Path(root).resolve()
        self.transparent = transparent
        self.loop = bool(loop)
        self.playing = False
        self.rate = 1.0
        self.last_error: str | None = None
        self.events = EventBus()
        self._position = 0.0
        self._width_override = width
        self._height_override = height
        self._cache = cache
        self._preview = ScenePreview(
            scene,
            props=props,
            root=self.root,
            width=width,
            height=height,
            transparent=transparent,
            cache=cache,
            cancelled=cancelled,
        )
        self.metadata = self._preview.metadata

    @property
    def duration(self) -> int:
        return self._preview.duration

    @property
    def fps(self):
        return self._preview.fps

    @property
    def width(self) -> int:
        return self._preview.width

    @property
    def height(self) -> int:
        return self._preview.height

    @property
    def props(self) -> dict[str, Any]:
        return dict(self._preview.props)

    @property
    def frame(self) -> int:
        return max(0, min(self.duration - 1, int(round(self._position))))

    @property
    def position(self) -> float:
        return self._position

    def on(self, event: str, callback: Callable[[dict[str, Any]], None]):
        return self.events.on(event, callback)

    def off(self, event: str, callback: Callable[[dict[str, Any]], None]) -> None:
        self.events.off(event, callback)

    def _emit(self, event: str, **payload: Any) -> None:
        self.events.emit(event, player=self.name, **payload)

    def seek(self, frame: int | float, *, clamp: bool = False) -> int:
        if isinstance(frame, bool) or not isinstance(frame, (int, float)) or not math.isfinite(float(frame)):
            raise ValueError("Player frame must be finite")
        value = float(frame)
        if clamp:
            value = max(0.0, min(float(self.duration - 1), value))
        elif value < 0 or value > self.duration - 1:
            raise ValueError(
                f"Frame {frame} is outside player range [0, {self.duration - 1}]"
            )
        self._position = value
        self._emit("seek", frame=self.frame)
        self._emit("frame", frame=self.frame)
        return self.frame

    def step(self, delta: int = 1) -> int:
        if isinstance(delta, bool) or not isinstance(delta, int):
            raise ValueError("Step delta must be an integer")
        target = max(0, min(self.duration - 1, self.frame + delta))
        return self.seek(target)

    def play(self, *, loop: bool | None = None) -> ScenePlayer:
        if loop is not None:
            self.loop = bool(loop)
        if not self.playing:
            self.playing = True
            self._emit("play", frame=self.frame, loop=self.loop)
        return self

    def pause(self) -> ScenePlayer:
        if self.playing:
            self.playing = False
            self._emit("pause", frame=self.frame)
        return self

    def toggle(self) -> ScenePlayer:
        return self.pause() if self.playing else self.play()

    def stop(self) -> ScenePlayer:
        paused = self.playing
        self.playing = False
        if paused:
            self._emit("pause", frame=self.frame)
        return self.seek(0)

    def set_rate(self, rate: float) -> ScenePlayer:
        value = float(rate)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("Playback rate must be positive and finite")
        self.rate = value
        self._emit("rate", rate=value)
        return self

    def set_loop(self, loop: bool) -> ScenePlayer:
        self.loop = bool(loop)
        self._emit("loop", loop=self.loop)
        return self

    def advance(self, delta_time: float) -> int:
        """Advance playback by wall time (seconds) when playing."""
        if not math.isfinite(delta_time) or delta_time < 0:
            raise ValueError("delta_time must be non-negative and finite")
        if not self.playing:
            return self.frame
        self._position += float(delta_time) * float(self.fps) * self.rate
        if self._position >= self.duration:
            if self.loop and self.duration > 0:
                self._position = self._position % self.duration
                self._emit("frame", frame=self.frame)
                return self.frame
            self._position = float(self.duration - 1)
            self.playing = False
            self._emit("frame", frame=self.frame)
            self._emit("ended", frame=self.frame)
            return self.frame
        self._emit("frame", frame=self.frame)
        return self.frame

    def _fallback(self) -> np.ndarray:
        return np.zeros((self.height, self.width, 4), dtype=np.uint8)

    def render(self, frame: int | float | None = None) -> np.ndarray:
        target = self.frame if frame is None else frame
        try:
            self._preview._width_override = self._width_override
            value = self._preview.frame(target)
            return value
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._emit("error", message=self.last_error)
            return self._fallback()

    def raw_render(self, frame: int | float | None = None) -> np.ndarray:
        target = self.frame if frame is None else frame
        return self._preview.frame(target)

    def recover(self) -> ScenePlayer:
        """Rebuild preview caches after an error without losing player state."""
        previous = self._preview
        props = dict(previous.props)
        frame = self.frame
        try:
            self._preview = ScenePreview(
                self.scene,
                props=props,
                root=self.root,
                width=self._width_override,
                height=self._height_override,
                transparent=self.transparent,
                cache=self._cache,
                cancelled=previous.evaluator.cancelled,
            )
            previous.close()
            self.metadata = self._preview.metadata
            self.last_error = None
            self._position = min(self._position, float(max(0, self.duration - 1)))
            if self.frame != frame:
                self._position = float(min(frame, max(0, self.duration - 1)))
            self._emit("recovered", frame=self.frame)
            return self
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._emit("error", message=self.last_error)
            raise

    def set_props(self, overrides: dict[str, Any]) -> ScenePlayer:
        try:
            self._preview.update_props(overrides)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._emit("error", message=self.last_error)
            raise
        self.metadata = self._preview.metadata
        self.last_error = None
        if self._position > self.duration - 1:
            self._position = float(self.duration - 1)
        self._emit("props", props=self.props, frame=self.frame)
        return self

    def resize(self, width: int, height: int) -> ScenePlayer:
        width = int(width)
        height = int(height)
        if width <= 0 or height <= 0:
            raise ValueError("Player dimensions must be positive")
        previous = self._preview
        new_preview = ScenePreview(
            self.scene,
            props=dict(previous.props),
            root=self.root,
            width=width,
            height=height,
            transparent=self.transparent,
            cache=self._cache,
            cancelled=previous.evaluator.cancelled,
        )
        self._preview = new_preview
        previous.close()
        self._width_override = width
        self._height_override = height
        self.metadata = new_preview.metadata
        self._emit("resize", width=width, height=height)
        return self

    def embed_config(
        self,
        *,
        controls: bool = True,
        autoplay: bool = False,
        loop: bool | None = None,
    ) -> dict[str, Any]:
        return {
            "scene_id": self.scene.id,
            "props": self.props,
            "width": self.width,
            "height": self.height,
            "fps": str(self.fps),
            "duration_in_frames": self.duration,
            "transparent": self.transparent,
            "autoplay": bool(autoplay),
            "loop": self.loop if loop is None else bool(loop),
            "controls": controls,
            "event_names": [
                "play",
                "pause",
                "seek",
                "frame",
                "ended",
                "props",
                "resize",
                "error",
                "recovered",
            ],
        }

    def embed_html(
        self,
        *,
        container_id: str | None = None,
        controls: bool = True,
        autoplay: bool = False,
        loop: bool | None = None,
        include_script: bool = True,
    ) -> str:
        element = container_id or f"openscissors-player-{uuid.uuid4().hex[:8]}"
        config = self.embed_config(controls=controls, autoplay=autoplay, loop=loop)
        config["container_id"] = element
        config_json = json.dumps(config, sort_keys=True).replace("</", "<\\/")
        script = ""
        if include_script:
            js = PLAYER_JS.read_text(encoding="utf8") if PLAYER_JS.is_file() else ""
            script = (
                f"<script>{js}</script>\n<script>\n"
                f"const config = {config_json};\n"
                "const host = document.getElementById(config.container_id);\n"
                "if (host && globalThis.OpenScissorsPlayer) {\n"
                "  globalThis.OpenScissorsPlayer.createPlayer({\n"
                "    ...config,\n"
                "    frameSource: host.dataset.frameSource || globalThis.openScissorsFrameSource,\n"
                "    onEvent: (event) => host.dispatchEvent(new CustomEvent('openscissors:' + event.type, { detail: event })),\n"
                "  });\n"
                "}\n</script>"
            )
        return (
            f'<div id="{element}" class="openscissors-player" '
            f'data-scene-id="{self.scene.id}"></div>\n{script}'
        )

    def thumbnail_bytes(
        self,
        frame: int | float = 0,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> bytes:
        if width is not None or height is not None:
            meta = effective_metadata(self.scene, self.props)
            target_w = width or round((height or meta.height) * meta.width / meta.height)
            target_h = height or round(target_w * meta.height / meta.width)
            with SceneEvaluator(
                self.scene,
                props=self.props,
                root=self.root,
                width=target_w,
                height=target_h,
                transparent=self.transparent,
            ) as evaluator:
                array = evaluator.frame(frame)
        else:
            array = self.raw_render(frame)
        buffer = io.BytesIO()
        Image.fromarray(array, "RGBA").save(buffer, format="PNG")
        return buffer.getvalue()

    def close(self) -> None:
        self._preview.close()

    def __enter__(self) -> ScenePlayer:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class SceneStudio:
    """Composition browser, prop inspector, timeline and player session."""

    def __init__(
        self,
        roots: list[Path | str] | tuple[Path | str, ...] | None = None,
        *,
        root: Path | str = ".",
        width: int | None = None,
        height: int | None = None,
        transparent: bool = False,
        cache: bool = True,
    ):
        default_root = Path(root).resolve()
        self.default_root = default_root
        self.roots = (
            [Path(item).resolve() for item in roots]
            if roots is not None
            else [default_root]
        )
        self.registry = SceneRegistry(self.roots)
        self.width_override = width
        self.height_override = height
        self.transparent = transparent
        self.cache = cache
        self.events = EventBus()
        self.summaries: list[SceneSummary] = []
        self.selected_id: str | None = None
        self.selected_root: Path = default_root
        self.player: ScenePlayer | None = None
        self.last_error: str | None = None
        self.reloads = 0
        self._selected_signature: tuple[str, int, int] | None = None
        self._pending_id: str | None = None
        self._thumbnails: dict[str, str] = {}
        self.refresh()

    def on(self, event: str, callback: Callable[[dict[str, Any]], None]):
        return self.events.on(event, callback)

    def off(self, event: str, callback: Callable[[dict[str, Any]], None]) -> None:
        self.events.off(event, callback)

    def _emit(self, event: str, **payload: Any) -> None:
        self.events.emit(event, **payload)

    def _refresh_summaries(self) -> None:
        self.summaries = self.registry.scan()

    def _summary(self, identifier: str) -> SceneSummary:
        matches = [item for item in self.summaries if item.id == identifier]
        if not matches:
            raise ValueError(f"Unknown scene: {identifier}")
        return matches[0]

    def _root_for(self, summary: SceneSummary) -> Path:
        relative = Path(summary.path)
        if relative.is_absolute() and relative.is_file():
            return relative.parent
        for root in self.roots:
            candidate = root / relative
            if candidate.is_file():
                return root
        raise ValueError(f"Scene file is no longer present: {summary.path}")

    def browser(self) -> dict[str, Any]:
        folders: dict[str, list[str]] = {}
        for item in self.summaries:
            if item.error is None:
                folders.setdefault(item.folder, []).append(item.id)
        return {
            "selected": self.selected_id,
            "folders": {key: sorted(value) for key, value in sorted(folders.items())},
            "scenes": [item.model_dump(mode="json") for item in self.summaries],
        }

    def list_scenes(self) -> list[SceneSummary]:
        return list(self.summaries)

    def open_scene(
        self,
        identifier: str,
        *,
        props: dict[str, Any] | None = None,
        frame: int | float = 0,
    ) -> ScenePlayer:
        self._refresh_summaries()
        summary = self._summary(identifier)
        self._pending_id = identifier
        if summary.error is not None:
            message = f"Scene {identifier} is invalid: {summary.error}"
            self.last_error = message
            self._emit("error", scene=identifier, message=message)
            raise ValueError(message)
        scene_root = self._root_for(summary)
        path = Path(summary.path)
        full_path = path if path.is_absolute() else scene_root / path
        try:
            from .schema import load_scene

            scene = load_scene(full_path)
            player = ScenePlayer(
                scene,
                props=props,
                root=scene_root,
                width=self.width_override,
                height=self.height_override,
                transparent=self.transparent,
                cache=self.cache,
                name=f"studio:{identifier}",
            )
            player.seek(frame, clamp=True)
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            self.last_error = message
            self._emit("error", scene=identifier, message=message)
            raise
        previous = self.player
        if previous is not None:
            previous.close()
        self.player = player
        self.selected_id = identifier
        self.selected_root = scene_root
        stat = full_path.stat()
        self._selected_signature = (str(full_path.resolve()), stat.st_mtime_ns, stat.st_size)
        self.last_error = None
        self._pending_id = None
        self._emit("select", scene=identifier, frame=player.frame)
        return player

    select_scene = open_scene

    def safe_open_scene(
        self,
        identifier: str,
        *,
        props: dict[str, Any] | None = None,
        frame: int | float = 0,
    ) -> ScenePlayer | None:
        try:
            return self.open_scene(identifier, props=props, frame=frame)
        except Exception:
            return None

    def refresh(self, *, reload_changed: bool = True) -> list[SceneSummary]:
        self._refresh_summaries()
        self.reloads += 1
        self._emit("reload", scenes=len(self.summaries))
        if reload_changed and self.selected_id is not None and self._selected_signature:
            matches = [item for item in self.summaries if item.id == self.selected_id]
            if not matches:
                broken_error: str | None = None
                for item in self.summaries:
                    if item.error is None:
                        continue
                    try:
                        broken_root = self._root_for(item)
                        broken_path = Path(item.path)
                        broken_full = (
                            broken_path
                            if broken_path.is_absolute()
                            else broken_root / broken_path
                        )
                        if str(broken_full.resolve()) == self._selected_signature[0]:
                            broken_error = item.error
                            break
                    except (OSError, ValueError):
                        continue
                if broken_error is not None:
                    message = f"Scene {self.selected_id} is invalid: {broken_error}"
                else:
                    message = f"Selected scene was removed: {self.selected_id}"
                self.last_error = message
                self._emit("error", scene=self.selected_id, message=message)
            else:
                summary = matches[0]
                if summary.error is not None:
                    message = f"Scene {self.selected_id} is invalid: {summary.error}"
                    self.last_error = message
                    self._emit("error", scene=self.selected_id, message=message)
                else:
                    try:
                        root = self._root_for(summary)
                        path = Path(summary.path)
                        full = path if path.is_absolute() else root / path
                        stat = full.stat()
                        signature = (str(full.resolve()), stat.st_mtime_ns, stat.st_size)
                    except OSError:
                        signature = self._selected_signature
                    if signature != self._selected_signature:
                        self._reload_selected()
        return list(self.summaries)

    def _reload_selected(self) -> ScenePlayer | None:
        if self.selected_id is None:
            return self.player
        old_player = self.player
        old_frame = old_player.frame if old_player is not None else 0
        old_props = dict(old_player.props) if old_player is not None else None
        try:
            player = self.open_scene(
                self.selected_id, props=old_props, frame=old_frame
            )
        except Exception:
            if old_props is not None:
                try:
                    player = self.open_scene(
                        self.selected_id, props=None, frame=old_frame
                    )
                except Exception:
                    return None
            else:
                return None
        self._emit("hot_reload", scene=self.selected_id, frame=player.frame)
        return player

    def recover(self) -> ScenePlayer | None:
        """Re-scan files and retry the failed selection after fixing inputs."""
        self._refresh_summaries()
        identifier = self._pending_id or self.selected_id
        if identifier is None:
            return self.player
        try:
            player = self.open_scene(identifier)
        except Exception:
            return None
        self._emit("recovered", scene=identifier, frame=player.frame)
        return player

    def props_inspector(self) -> list[dict[str, Any]]:
        if self.player is None:
            raise ValueError("Select a scene before inspecting props")
        scene = self.player.scene
        current = self.player.props
        return [
            {
                "name": name,
                "type": spec.type,
                "required": spec.required,
                "default": spec.default,
                "description": spec.description,
                "choices": list(spec.choices),
                "minimum": spec.minimum,
                "maximum": spec.maximum,
                "value": current.get(name),
            }
            for name, spec in scene.props.items()
        ]

    def update_props(self, overrides: dict[str, Any]) -> ScenePlayer:
        if self.player is None:
            raise ValueError("Select a scene before updating props")
        try:
            self.player.set_props(overrides)
        except Exception as exc:
            self.last_error = str(exc)
            self._emit("error", scene=self.selected_id, message=str(exc))
            raise
        self.last_error = None
        self._emit("props", scene=self.selected_id, props=self.player.props)
        return self.player

    def timeline(self) -> dict[str, Any]:
        if self.player is None:
            raise ValueError("Select a scene before reading its timeline")
        rows = []
        for layer in iter_layers(self.player.scene.layers):
            rows.append(
                {
                    "layer_id": layer.id,
                    "kind": layer.kind,
                    "enabled": layer.enabled,
                    "from_frame": layer.from_frame,
                    "duration_in_frames": layer.duration_in_frames,
                    "trim_start": layer.trim_start,
                }
            )
        return {
            "scene": self.player.scene.id,
            "fps": str(self.player.fps),
            "duration_in_frames": self.player.duration,
            "playhead": self.player.frame,
            "tracks": rows,
            "cues": sum(
                len(layer.cues)
                for layer in iter_layers(self.player.scene.layers)
                if layer.kind == "captions"
            ),
        }

    def layer_paths(self) -> dict[str, str]:
        if self.player is None:
            raise ValueError("Select a scene first")
        return layer_paths(self.player.scene)

    def inspect(self, path: str | None = None) -> Any:
        if self.player is None:
            raise ValueError("Select a scene first")
        return inspect_scene(self.player.scene, path)

    def patch_properties(self, patches: dict[str, Any]) -> ScenePlayer:
        """Validate property patches, then hot-swap the player scene."""
        if self.player is None:
            raise ValueError("Select a scene before patching properties")
        try:
            patched = patch_scene_many(self.player.scene, patches)
        except Exception as exc:
            self.last_error = str(exc)
            self._emit("error", scene=self.selected_id, message=str(exc))
            raise
        previous = self.player
        try:
            player = ScenePlayer(
                patched,
                props=previous.props,
                root=previous.root,
                width=previous.width,
                height=previous.height,
                transparent=previous.transparent,
                cache=self.cache,
                loop=previous.loop,
                name=previous.name,
            )
            player.seek(min(previous.frame, max(0, player.duration - 1)))
        except Exception as exc:
            self.last_error = str(exc)
            self._emit("error", scene=self.selected_id, message=str(exc))
            raise
        previous.close()
        self.player = player
        self.last_error = None
        self._emit("patch", scene=self.selected_id, paths=sorted(patches))
        return player

    def play(self, *, loop: bool | None = None) -> ScenePlayer:
        if self.player is None:
            raise ValueError("Select a scene before playback")
        return self.player.play(loop=loop)

    def pause(self) -> ScenePlayer:
        if self.player is None:
            raise ValueError("Select a scene before playback")
        return self.player.pause()

    def step(self, delta: int = 1) -> int:
        if self.player is None:
            raise ValueError("Select a scene before stepping")
        return self.player.step(delta)

    def seek(self, frame: int | float, *, clamp: bool = True) -> int:
        if self.player is None:
            raise ValueError("Select a scene before seeking")
        return self.player.seek(frame, clamp=clamp)

    def advance(self, delta_time: float) -> int:
        if self.player is None:
            raise ValueError("Select a scene before playback")
        return self.player.advance(delta_time)

    def resize(self, width: int, height: int) -> ScenePlayer:
        if self.player is None:
            raise ValueError("Select a scene before resizing")
        width = int(width)
        height = int(height)
        if width <= 0 or height <= 0:
            raise ValueError("Player dimensions must be positive")
        self.player.resize(width, height)
        self.width_override = width
        self.height_override = height
        self._emit("resize", width=self.width_override, height=self.height_override)
        return self.player

    def set_aspect(self, aspect: str, *, width: int | None = None) -> ScenePlayer:
        try:
            numerator, denominator = (int(part) for part in aspect.split(":"))
        except Exception as exc:
            raise ValueError("Aspect ratio must use W:H integers") from exc
        if numerator <= 0 or denominator <= 0:
            raise ValueError("Aspect ratio must be positive")
        target_width = int(width) if width is not None else (self.player.width if self.player else 1280)
        target_height = max(1, round(target_width * denominator / numerator))
        return self.resize(target_width, target_height)

    def thumbnail(
        self,
        identifier: str | None = None,
        *,
        frame: int | float = 0,
        width: int = 160,
        height: int | None = None,
        transparent: bool | None = None,
    ) -> Path:
        if width <= 0:
            raise ValueError("Thumbnail width must be positive")
        if identifier is not None and (self.player is None or identifier != self.selected_id):
            summary = self._summary(identifier)
            if summary.error:
                raise ValueError(f"Scene {identifier} is invalid: {summary.error}")
            root = self._root_for(summary)
            path = Path(summary.path)
            full = path if path.is_absolute() else root / path
            from .schema import load_scene

            scene = load_scene(full)
            props = resolve_props(scene)
            root_for_scene = root
        elif self.player is not None:
            scene = self.player.scene
            props = self.player.props
            root_for_scene = self.player.root
        else:
            raise ValueError("Select a scene before generating thumbnails")
        metadata = effective_metadata(scene, props)
        target_height = height or max(1, round(width * metadata.height / metadata.width))
        alpha = self.transparent if transparent is None else transparent
        digest = hashlib.sha256(
            json.dumps(
                {
                    "scene": scene.id,
                    "scene_digest": hashlib.sha256(
                        canonical_scene_json(scene).encode()
                    ).hexdigest()[:16],
                    "props": props,
                    "frame": frame,
                    "width": width,
                    "height": target_height,
                    "transparent": alpha,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()[:16]
        directory = root_for_scene / ".osc" / "scene-thumbnails"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{scene.id}_{digest}.png"
        if not path.is_file():
            with SceneEvaluator(
                scene,
                props=props,
                root=root_for_scene,
                width=width,
                height=target_height,
                transparent=alpha,
            ) as evaluator:
                array = evaluator.frame(frame)
            temporary = directory / f".tmp-{uuid.uuid4().hex}.png"
            try:
                Image.fromarray(array, "RGBA").save(temporary, format="PNG")
                temporary.replace(path)
            finally:
                if temporary.exists():
                    temporary.unlink()
        self._thumbnails[scene.id] = str(path)
        self._emit("thumbnail", scene=scene.id, path=str(path), frame=frame, width=width)
        return path

    def embed_config(self, **kwargs: Any) -> dict[str, Any]:
        if self.player is None:
            raise ValueError("Select a scene before exporting embed config")
        return self.player.embed_config(**kwargs)

    def embed_html(self, **kwargs: Any) -> str:
        if self.player is None:
            raise ValueError("Select a scene before exporting embed HTML")
        return self.player.embed_html(**kwargs)

    def close(self) -> None:
        if self.player is not None:
            self.player.close()
            self.player = None

    def __enter__(self) -> SceneStudio:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
