"""Versioned, deterministic native scene records.

Scenes are plain JSON documents. Loading, validating and migrating a scene
never executes TSX or any other external code.
"""

from __future__ import annotations

import json
import math
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self

from pydantic import Field, JsonValue, field_validator, model_validator

from ..animation import Ease
from ..colors import Color, normalize, rgba
from ..effects import Card
from ..timing import Count, Rational, Record

SCHEMA_VERSION = 1
MAX_NESTING = 8
SceneId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")]
PropName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class Box(Record):
    """A normalized rectangle. Coordinates are fractions of canvas width/height."""

    x: float = 0.0
    y: float = 0.0
    width: float = Field(default=1.0, gt=0)
    height: float = Field(default=1.0, gt=0)


FULL_BOX = Box()
TEXT_BOX = Box(x=0.05, y=0.05, width=0.9, height=0.9)
DEFAULT_BOX = Box(x=0.1, y=0.1, width=0.8, height=0.8)


class TrackKey(Record):
    at: float
    value: float
    ease: Ease = "linear"


class NumberTrack(Record):
    kind: Literal["track"] = "track"
    keys: tuple[TrackKey, ...] = Field(min_length=1)
    extrapolate: Literal["clamp", "linear"] = "clamp"

    @model_validator(mode="after")
    def check_order(self) -> Self:
        for left, right in zip(self.keys, self.keys[1:], strict=False):
            if left.at >= right.at:
                raise ValueError("Animation key times must be strictly increasing")
        return self


class NoiseValue(Record):
    kind: Literal["noise"] = "noise"
    seed: int = Field(default=0, ge=0, le=2147483647)
    amplitude: float = 1.0
    frequency: float = Field(default=1.0, gt=0, le=10000)
    octaves: int = Field(default=1, ge=1, le=8)
    offset: float = 0.0


class RandomValue(Record):
    kind: Literal["random"] = "random"
    seed: int = Field(default=0, ge=0, le=2147483647)
    minimum: float = 0.0
    maximum: float = 1.0
    every: int = Field(default=1, gt=0, le=100000)

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.minimum > self.maximum:
            raise ValueError("Random minimum must not exceed maximum")
        return self


NumberValue = float | NumberTrack | NoiseValue | RandomValue


class ColorKey(Record):
    at: float
    value: Color
    ease: Ease = "linear"


class ColorTrack(Record):
    kind: Literal["color_track"] = "color_track"
    keys: tuple[ColorKey, ...] = Field(min_length=1)
    extrapolate: Literal["clamp", "linear"] = "clamp"

    @model_validator(mode="after")
    def check_order(self) -> Self:
        for left, right in zip(self.keys, self.keys[1:], strict=False):
            if left.at >= right.at:
                raise ValueError("Color key times must be strictly increasing")
        return self


class GradientStop(Record):
    offset: float = Field(ge=0, le=1)
    color: Color


class Gradient(Record):
    kind: Literal["linear", "radial"] = "linear"
    angle: float = 0.0
    stops: tuple[GradientStop, ...] = Field(min_length=2)
    center: tuple[float, float] = (0.5, 0.5)
    radius: float = Field(default=0.5, gt=0, le=2)

    @model_validator(mode="after")
    def check_stops(self) -> Self:
        for left, right in zip(self.stops, self.stops[1:], strict=False):
            if left.offset >= right.offset:
                raise ValueError("Gradient stop offsets must be strictly increasing")
        return self


ColorValue = Color | ColorTrack
PaintValue = Color | ColorTrack | Gradient


class Transform(Record):
    """Layer transform channels matching the existing Picture channel semantics."""

    x: NumberValue = 0.5
    y: NumberValue = 0.5
    scale: NumberValue = 1.0
    rotation: NumberValue = 0.0
    opacity: NumberValue = 1.0
    anchor_x: NumberValue = 0.5
    anchor_y: NumberValue = 0.5

    @model_validator(mode="after")
    def check_literals(self) -> Self:
        if isinstance(self.scale, (int, float)) and not 0 < self.scale <= 64:
            raise ValueError("Transform scale must be in (0, 64]")
        if isinstance(self.opacity, (int, float)) and not 0 <= self.opacity <= 1:
            raise ValueError("Transform opacity must be between 0 and 1")
        for name in ("anchor_x", "anchor_y"):
            value = getattr(self, name)
            if isinstance(value, (int, float)) and not 0 <= value <= 1:
                raise ValueError(f"Transform {name} must be between 0 and 1")
        return self


class SceneMask(Record):
    shape: Literal["ellipse", "rectangle"] = "ellipse"
    x: NumberValue = 0.5
    y: NumberValue = 0.5
    width: NumberValue = 0.25
    height: NumberValue = 0.25
    feather: float = Field(default=0.0, ge=0, le=1)
    invert: bool = False

    @model_validator(mode="after")
    def check_literals(self) -> Self:
        for name in ("x", "y"):
            value = getattr(self, name)
            if isinstance(value, (int, float)) and not 0 <= value <= 1:
                raise ValueError(f"Mask {name} must be between 0 and 1")
        for name in ("width", "height"):
            value = getattr(self, name)
            if isinstance(value, (int, float)) and not 0 < value <= 1:
                raise ValueError(f"Mask {name} must be in (0, 1]")
        return self


class LayerBase(Record):
    id: SceneId
    enabled: bool = True
    from_frame: int = 0
    duration_in_frames: int | None = Field(default=None, gt=0)
    trim_start: int = Field(default=0, ge=0)


class VisualLayer(LayerBase):
    transform: Transform = Transform()
    mask: SceneMask | None = None
    blend: Literal["normal", "screen", "multiply", "add"] = "normal"


class SolidLayer(VisualLayer):
    kind: Literal["solid"] = "solid"
    color: ColorValue = "#000000"


class RectLayer(VisualLayer):
    kind: Literal["rect"] = "rect"
    box: Box = DEFAULT_BOX
    radius: float = Field(default=0.0, ge=0, le=0.5)
    fill: PaintValue | None = "#FFFFFF"
    stroke: ColorValue | None = None
    stroke_width: float = Field(default=0.0, ge=0, le=1)

    @model_validator(mode="after")
    def check_stroke(self) -> Self:
        if self.stroke_width > 0 and self.stroke is None:
            raise ValueError("Rect stroke_width requires a stroke color")
        return self


class EllipseLayer(VisualLayer):
    kind: Literal["ellipse"] = "ellipse"
    box: Box = DEFAULT_BOX
    fill: PaintValue | None = "#FFFFFF"
    stroke: ColorValue | None = None
    stroke_width: float = Field(default=0.0, ge=0, le=1)

    @model_validator(mode="after")
    def check_stroke(self) -> Self:
        if self.stroke_width > 0 and self.stroke is None:
            raise ValueError("Ellipse stroke_width requires a stroke color")
        return self


class PathLayer(VisualLayer):
    kind: Literal["path"] = "path"
    d: str = Field(min_length=1, max_length=100000)
    box: Box = FULL_BOX
    view_box: tuple[float, float, float, float] = (0.0, 0.0, 100.0, 100.0)
    preserve_aspect: bool = True
    fill: PaintValue | None = None
    stroke: ColorValue | None = "#FFFFFF"
    stroke_width: float = Field(default=0.01, ge=0, le=1)
    trim_start: NumberValue = 0.0
    trim_end: NumberValue = 1.0
    linecap: Literal["butt", "round", "square"] = "butt"
    linejoin: Literal["miter", "round", "bevel"] = "round"

    @model_validator(mode="after")
    def check_path(self) -> Self:
        if self.view_box[2] <= 0 or self.view_box[3] <= 0:
            raise ValueError("Path view_box requires positive width and height")
        if self.fill is None and (self.stroke is None or self.stroke_width == 0):
            raise ValueError("Path requires a fill or a visible stroke")
        return self


class SvgLayer(VisualLayer):
    kind: Literal["svg"] = "svg"
    markup: str = Field(min_length=1, max_length=2000000)
    box: Box = FULL_BOX

    @field_validator("markup")
    @classmethod
    def check_markup(cls, value: str) -> str:
        lowered = value.lower()
        if "<!doctype" in lowered or "<!entity" in lowered:
            raise ValueError("SVG markup must not include a document type or entities")
        return value


class CardLayer(VisualLayer):
    kind: Literal["card"] = "card"
    card: Card = Card()


class TextLayer(VisualLayer):
    kind: Literal["text"] = "text"
    text: str = Field(default="", max_length=20000)
    box: Box = TEXT_BOX
    font_family: str = "Arial"
    font_file: str | None = None
    font_index: int = Field(default=0, ge=0)
    size: float = Field(default=0.08, gt=0, le=1)
    weight: int = Field(default=400, ge=1, le=1000)
    italic: bool = False
    line_height: float = Field(default=1.2, ge=0.5, le=3)
    letter_spacing: float = Field(default=0.0, ge=-0.5, le=2)
    color: ColorValue = "#FFFFFF"
    align: Literal["left", "center", "right"] = "left"
    valign: Literal["top", "middle", "bottom"] = "top"
    wrap: bool = True
    fit: Literal["none", "shrink"] = "none"
    outline: float = Field(default=0.0, ge=0, le=0.5)
    outline_color: Color = "#000000"
    shadow: float = Field(default=0.0, ge=0, le=0.5)
    shadow_color: Color = "#00000080"


class SceneCaption(Record):
    text: str = Field(min_length=1, max_length=10000)
    start_frame: int = Field(ge=0)
    end_frame: int = Field(gt=0)
    font: str = "Arial"
    font_file: str | None = None
    font_index: int = Field(default=0, ge=0)
    size: float = Field(default=0.055, gt=0, le=1)
    color: ColorValue = "#FFFFFF"
    weight: int = Field(default=700, ge=1, le=1000)
    italic: bool = False
    underline: bool = False
    strikeout: bool = False
    spacing: float = 0.0
    scale_x: float = Field(default=100.0, gt=0, le=1000)
    scale_y: float = Field(default=100.0, gt=0, le=1000)
    angle: float = 0.0
    outline: float = Field(default=0.002, ge=0, le=0.2)
    outline_color: Color = "#000000"
    shadow: float = Field(default=0.0, ge=0, le=0.2)
    shadow_color: Color = "#00000080"
    box: bool = False
    alignment: int = Field(default=2, ge=1, le=9)
    position: tuple[float, float] | None = None
    margin: float = Field(default=0.05, ge=0, le=0.5)
    fade_ms: tuple[int, int] = (0, 0)

    @model_validator(mode="after")
    def check_caption(self) -> Self:
        if self.end_frame <= self.start_frame:
            raise ValueError("Caption cue requires end_frame after start_frame")
        if self.position is not None:
            if any(not 0 <= value <= 1 for value in self.position):
                raise ValueError("Caption position is normalized to the canvas")
        return self


class CaptionsLayer(LayerBase):
    kind: Literal["captions"] = "captions"
    cues: tuple[SceneCaption, ...] = Field(min_length=1)


class ImageLayer(VisualLayer):
    kind: Literal["image"] = "image"
    asset: SceneId
    fit: Literal["contain", "cover", "stretch"] = "contain"
    box: Box = FULL_BOX
    interpolation: Literal["nearest", "bilinear", "lanczos"] = "bilinear"


class AnimatedImageLayer(VisualLayer):
    kind: Literal["animated_image"] = "animated_image"
    asset: SceneId
    fit: Literal["contain", "cover", "stretch"] = "contain"
    box: Box = FULL_BOX
    loop: bool = True
    playback_rate: float = Field(default=1.0, gt=0, le=16)


class VideoLayer(VisualLayer):
    kind: Literal["video"] = "video"
    asset: SceneId
    fit: Literal["contain", "cover", "stretch"] = "contain"
    box: Box = FULL_BOX
    source_start: Rational = Fraction(0)
    play_audio: bool = True
    volume: float = Field(default=1.0, ge=0, le=4)
    loop: bool = False
    sampling: Literal["nearest", "blend", "flow"] = "nearest"

    @field_validator("source_start")
    @classmethod
    def check_source_start(cls, value: Fraction) -> Fraction:
        if value < 0:
            raise ValueError("Video source_start cannot be negative")
        return value


class AudioLayer(LayerBase):
    kind: Literal["audio"] = "audio"
    asset: SceneId
    source_start: Rational = Fraction(0)
    volume: float = Field(default=1.0, ge=0, le=4)
    fade_in_frames: int = Field(default=0, ge=0)
    fade_out_frames: int = Field(default=0, ge=0)

    @field_validator("source_start")
    @classmethod
    def check_source_start(cls, value: Fraction) -> Fraction:
        if value < 0:
            raise ValueError("Audio source_start cannot be negative")
        return value


class ChartPoint(Record):
    label: str = ""
    value: float
    color: Color | None = None


class ChartLayer(VisualLayer):
    kind: Literal["chart"] = "chart"
    chart: Literal["bar", "line", "pie", "area"] = "bar"
    data: tuple[ChartPoint, ...] = ()
    data_from_prop: PropName | None = None
    box: Box = DEFAULT_BOX
    title: str = ""
    colors: tuple[Color, ...] = ("#F3CB71", "#A9F2D4", "#F28F8F", "#8FB8F2", "#D6A7F2")
    background: Color = "#00000000"
    axis: bool = True
    grid: bool = True
    show_values: bool = False
    font_family: str = "Arial"
    font_file: str | None = None
    font_size: float = Field(default=0.03, gt=0, le=1)
    text_color: Color = "#FFFFFF"
    progress: NumberValue = 1.0
    max_value: float | None = None
    padding: float = Field(default=0.08, ge=0, le=0.45)

    @model_validator(mode="after")
    def check_data(self) -> Self:
        if not self.data and self.data_from_prop is None:
            raise ValueError("Chart requires data or data_from_prop")
        if self.chart == "pie" and any(point.value < 0 for point in self.data):
            raise ValueError("Pie charts require non-negative values")
        if self.max_value is not None and self.max_value <= 0:
            raise ValueError("Chart max_value must be positive")
        return self


class WaveformLayer(VisualLayer):
    kind: Literal["waveform"] = "waveform"
    asset: SceneId
    box: Box = DEFAULT_BOX
    color: ColorValue = "#A9F2D4"
    background: Color = "#00000000"
    bars: Count = 64
    mode: Literal["window", "full"] = "window"
    window_seconds: float = Field(default=1.0, gt=0, le=120)

    @field_validator("bars")
    @classmethod
    def check_bars(cls, value: int) -> int:
        if not 1 <= value <= 512:
            raise ValueError("Waveform bars must be between 1 and 512")
        return value


class SpectrumLayer(VisualLayer):
    kind: Literal["spectrum"] = "spectrum"
    asset: SceneId
    box: Box = DEFAULT_BOX
    color: ColorValue = "#F3CB71"
    background: Color = "#00000000"
    bands: Count = 32
    window_seconds: float = Field(default=0.05, gt=0, le=5)
    scale: Literal["log", "linear"] = "log"
    min_db: float = Field(default=-72.0, ge=-160, le=0)

    @field_validator("bands")
    @classmethod
    def check_bands(cls, value: int) -> int:
        if not 1 <= value <= 256:
            raise ValueError("Spectrum bands must be between 1 and 256")
        return value


class ParticleState(Record):
    x: float
    y: float
    vx: float
    vy: float


class SimulationCheckpoint(Record):
    frame: int = Field(ge=0)
    state: tuple[ParticleState, ...] = Field(min_length=1)
    config_digest: str = Field(min_length=1)


class SimulationLayer(VisualLayer):
    kind: Literal["simulation"] = "simulation"
    seed: int = Field(default=0, ge=0, le=2147483647)
    count: int = Field(default=16, ge=1, le=256)
    gravity: float = Field(default=2.0, ge=-20, le=20)
    restitution: float = Field(default=0.75, ge=0, le=1)
    radius: float = Field(default=0.012, gt=0, le=0.2)
    color: ColorValue = "#FFFFFF"
    colors: tuple[Color, ...] = ()
    preroll: int | None = Field(default=None, ge=0, le=100000)
    checkpoint: SimulationCheckpoint | None = None

    @model_validator(mode="after")
    def check_state(self) -> Self:
        if self.preroll is None and self.checkpoint is None:
            raise ValueError(
                "Stateful simulation requires explicit preroll or checkpoint"
            )
        if self.checkpoint is not None and len(self.checkpoint.state) != self.count:
            raise ValueError("Simulation checkpoint particle count must match count")
        return self


class GroupLayer(LayerBase):
    kind: Literal["group"] = "group"
    children: tuple[Layer, ...] = ()


class SequenceLayer(LayerBase):
    kind: Literal["sequence"] = "sequence"
    children: tuple[Layer, ...] = ()


class LoopLayer(LayerBase):
    kind: Literal["loop"] = "loop"
    children: tuple[Layer, ...] = ()
    loop_duration_in_frames: Count
    times: Count | None = None


class FreezeLayer(LayerBase):
    kind: Literal["freeze"] = "freeze"
    children: tuple[Layer, ...] = ()
    frame: int = Field(ge=0)


class TimeRemapLayer(LayerBase):
    kind: Literal["time_remap"] = "time_remap"
    children: tuple[Layer, ...] = ()
    mapping: NumberTrack


class SceneTransition(Record):
    kind: Literal["dissolve", "wipe", "slide", "push", "dip", "luma"] = "dissolve"
    duration_in_frames: Count
    direction: Literal["left", "right", "up", "down"] = "left"
    ease: Ease = "linear"
    color: Color = "#000000"


class SeriesEntry(Record):
    layer: Layer
    duration_in_frames: Count


class TransitionEntry(Record):
    layer: Layer
    duration_in_frames: Count
    transition: SceneTransition | None = None


class SeriesLayer(LayerBase):
    kind: Literal["series"] = "series"
    items: tuple[SeriesEntry, ...] = Field(min_length=1)

    @property
    def total_duration(self) -> int:
        return sum(item.duration_in_frames for item in self.items)


class TransitionSeriesLayer(LayerBase):
    kind: Literal["transition_series"] = "transition_series"
    items: tuple[TransitionEntry, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_transitions(self) -> Self:
        if self.items[-1].transition is not None:
            raise ValueError("The final transition series item cannot have a transition")
        for index, (item, following) in enumerate(
            zip(self.items, self.items[1:], strict=False)
        ):
            transition = item.transition
            if transition is None:
                continue
            frames = transition.duration_in_frames
            if frames > item.duration_in_frames:
                raise ValueError(
                    f"Transition after item {index} exceeds the outgoing item duration"
                )
            if frames > following.duration_in_frames:
                raise ValueError(
                    f"Transition after item {index} exceeds the incoming item duration"
                )
        starts = self.starts()
        for index, item in enumerate(self.items):
            end = starts[index] + item.duration_in_frames
            for later in range(index + 2, len(self.items)):
                if starts[later] < end:
                    raise ValueError("Transition series items overlap non-adjacent items")
        return self

    def starts(self) -> list[int]:
        result: list[int] = []
        cursor = 0
        for index, item in enumerate(self.items):
            result.append(cursor)
            if index < len(self.items) - 1 and item.transition is not None:
                cursor += item.duration_in_frames - item.transition.duration_in_frames
            else:
                cursor += item.duration_in_frames
        return result

    @property
    def total_duration(self) -> int:
        starts = self.starts()
        return starts[-1] + self.items[-1].duration_in_frames


class SceneLayer(VisualLayer):
    kind: Literal["scene"] = "scene"
    scene: Scene
    props: dict[PropName, JsonValue] = {}
    box: Box = Box(x=0.0, y=0.0, width=1.0, height=1.0)
    fit: Literal["contain", "cover", "stretch"] = "contain"


Layer = Annotated[
    SolidLayer
    | RectLayer
    | EllipseLayer
    | PathLayer
    | SvgLayer
    | CardLayer
    | TextLayer
    | CaptionsLayer
    | ImageLayer
    | AnimatedImageLayer
    | VideoLayer
    | AudioLayer
    | ChartLayer
    | WaveformLayer
    | SpectrumLayer
    | SimulationLayer
    | GroupLayer
    | SequenceLayer
    | LoopLayer
    | FreezeLayer
    | TimeRemapLayer
    | SeriesLayer
    | TransitionSeriesLayer
    | SceneLayer,
    Field(discriminator="kind"),
]


class SceneAsset(Record):
    id: SceneId
    kind: Literal["image", "video", "audio", "animated_image"] = "image"
    path: str = Field(min_length=1, max_length=4096)
    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    label: str = ""

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        if "\\" in value or value.startswith("/"):
            raise ValueError("Scene asset paths must be relative POSIX paths")
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts:
            raise ValueError("Scene asset paths must be relative")
        if any(part in ("..", "") for part in path.parts) or "." in path.parts:
            raise ValueError("Scene asset paths must not escape or contain '.' segments")
        return value


class PropSpec(Record):
    type: Literal[
        "string", "number", "integer", "boolean", "color", "enum", "array", "object"
    ] = "string"
    default: JsonValue | None = None
    required: bool = False
    description: str = ""
    choices: tuple[JsonValue, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    item_type: Literal["string", "number", "integer", "boolean"] | None = None

    @model_validator(mode="after")
    def check_spec(self) -> Self:
        if self.required and self.default is not None:
            raise ValueError("Required props cannot define a default")
        if self.type == "enum":
            if not self.choices:
                raise ValueError("Enum props require choices")
            if self.default is not None and self.default not in self.choices:
                raise ValueError("Enum default must be one of the choices")
        if self.default is not None:
            validate_prop_value(self, self.default)
        if self.minimum is not None and self.maximum is not None:
            if self.minimum > self.maximum:
                raise ValueError("Prop minimum must not exceed maximum")
        return self


def validate_prop_value(spec: PropSpec, value: JsonValue) -> JsonValue:
    """Validate one declared input value and return its normalized JSON value."""
    if value is None:
        if spec.required:
            raise ValueError("Required prop cannot be null")
        return None
    kind = spec.type
    if kind == "string":
        if not isinstance(value, str):
            raise ValueError("Expected a string prop")
        return value
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Expected a number prop")
        if not math.isfinite(float(value)):
            raise ValueError("Number prop must be finite")
        number = float(value)
        if spec.minimum is not None and number < spec.minimum:
            raise ValueError("Number prop is below its minimum")
        if spec.maximum is not None and number > spec.maximum:
            raise ValueError("Number prop is above its maximum")
        return number
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("Expected an integer prop")
        if spec.minimum is not None and value < spec.minimum:
            raise ValueError("Integer prop is below its minimum")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError("Integer prop is above its maximum")
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError("Expected a boolean prop")
        return value
    if kind == "color":
        if not isinstance(value, str):
            raise ValueError("Expected a color prop")
        rgba(value)
        return normalize(value)
    if kind == "enum":
        if value not in spec.choices:
            raise ValueError("Prop value is not one of the declared choices")
        return value
    if kind == "array":
        if not isinstance(value, list):
            raise ValueError("Expected an array prop")
        if spec.item_type is not None:
            for item in value:
                _validate_scalar(spec.item_type, item)
        return list(value)
    if kind == "object":
        if not isinstance(value, dict):
            raise ValueError("Expected an object prop")
        return dict(value)
    raise ValueError(f"Unsupported prop type: {kind}")


def _validate_scalar(kind: str, value: JsonValue) -> None:
    if kind == "string" and not isinstance(value, str):
        raise ValueError("Expected string array items")
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Expected numeric array items")
        if not math.isfinite(float(value)):
            raise ValueError("Array numbers must be finite")
    if kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
        raise ValueError("Expected integer array items")
    if kind == "boolean" and not isinstance(value, bool):
        raise ValueError("Expected boolean array items")


class DynamicMetadata(Record):
    """Prop names that override composition metadata at render time."""

    width: PropName | None = None
    height: PropName | None = None
    fps: PropName | None = None
    duration_in_frames: PropName | None = None


def _walk_layers(layers: tuple[Layer, ...]):
    for layer in layers:
        yield layer
        if isinstance(layer, (GroupLayer, SequenceLayer, LoopLayer, FreezeLayer, TimeRemapLayer)):
            yield from _walk_layers(layer.children)
        elif isinstance(layer, SeriesLayer):
            for item in layer.items:
                yield from _walk_layers((item.layer,))
        elif isinstance(layer, TransitionSeriesLayer):
            for item in layer.items:
                yield from _walk_layers((item.layer,))
        elif isinstance(layer, SceneLayer):
            # Nested scenes own their own ID namespace.
            continue


class Scene(Record):
    schema_version: Literal[1] = 1
    id: SceneId
    title: str = ""
    folder: str = ""
    width: Count = 1280
    height: Count = 720
    fps: Rational = Field(default=Fraction(30), gt=0)
    duration_in_frames: Count = 90
    background: Color = "#000000"
    seed: int = Field(default=0, ge=0, le=2147483647)
    props: dict[PropName, PropSpec] = {}
    metadata: DynamicMetadata = DynamicMetadata()
    assets: tuple[SceneAsset, ...] = ()
    layers: tuple[Layer, ...] = ()

    @field_validator("fps")
    @classmethod
    def check_fps(cls, value: Fraction) -> Fraction:
        if value <= 0:
            raise ValueError("Scene fps must be positive")
        return value

    @model_validator(mode="after")
    def check_scene(self) -> Self:
        ids = [asset.id for asset in self.assets]
        if len(set(ids)) != len(ids):
            raise ValueError("Scene asset IDs must be unique")
        layer_ids = [layer.id for layer in _walk_layers(self.layers)]
        if len(set(layer_ids)) != len(layer_ids):
            duplicate = next(
                item for item in layer_ids if layer_ids.count(item) > 1
            )
            raise ValueError(f"Duplicate layer ID: {duplicate}")
        assets = {asset.id: asset for asset in self.assets}
        for layer in _walk_layers(self.layers):
            expected = {
                ImageLayer: "image",
                AnimatedImageLayer: "animated_image",
                VideoLayer: "video",
                AudioLayer: "audio",
                WaveformLayer: "audio",
                SpectrumLayer: "audio",
            }.get(type(layer))
            if expected is not None:
                asset = assets.get(layer.asset)
                if asset is None:
                    raise ValueError(
                        f"Layer {layer.id} references unknown asset: {layer.asset}"
                    )
                if asset.kind != expected:
                    raise ValueError(
                        f"Layer {layer.id} requires a {expected} asset, "
                        f"but {asset.id} is {asset.kind}"
                    )
            if isinstance(layer, ChartLayer) and layer.data_from_prop is not None:
                if layer.data_from_prop not in self.props:
                    raise ValueError(
                        "Chart data_from_prop references unknown prop: "
                        f"{layer.data_from_prop}"
                    )
            if isinstance(layer, TextLayer):
                _validate_template_props(self, layer.text)
        for name in (
            self.metadata.width,
            self.metadata.height,
            self.metadata.fps,
            self.metadata.duration_in_frames,
        ):
            if name is not None and name not in self.props:
                raise ValueError(f"Dynamic metadata references unknown prop: {name}")
        for name, kinds in (
            (self.metadata.width, ("integer",)),
            (self.metadata.height, ("integer",)),
            (self.metadata.fps, ("number", "integer")),
            (self.metadata.duration_in_frames, ("integer",)),
        ):
            if name is None:
                continue
            spec = self.props[name]
            if spec.type not in kinds:
                raise ValueError(f"Dynamic metadata prop {name} has the wrong type")
            if spec.default is not None and float(spec.default) <= 0:
                raise ValueError(f"Dynamic metadata prop {name} must be positive")
        return self


def _validate_template_props(scene: Scene, text: str) -> None:
    for name in template_names(text):
        if name not in scene.props:
            raise ValueError(f"Text template references unknown prop: {name}")


def template_names(text: str) -> tuple[str, ...]:
    """Return placeholder names in a `{prop}` text template."""
    names: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "{" and index + 1 < len(text) and text[index + 1] == "{":
            index += 2
            continue
        if char == "}" and index + 1 < len(text) and text[index + 1] == "}":
            index += 2
            continue
        if char == "{":
            end = text.find("}", index + 1)
            if end != -1:
                name = text[index + 1 : end]
                if name and all(c.isalnum() or c == "_" for c in name) and not name[0].isdigit():
                    names.append(name)
                    index = end + 1
                    continue
        index += 1
    return tuple(names)


def render_template(text: str, props: dict[str, Any]) -> str:
    """Replace `{prop}` placeholders; doubled braces escape literal braces."""
    output: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "{" and index + 1 < len(text) and text[index + 1] == "{":
            output.append("{")
            index += 2
            continue
        if char == "}" and index + 1 < len(text) and text[index + 1] == "}":
            output.append("}")
            index += 2
            continue
        if char == "{":
            end = text.find("}", index + 1)
            if end != -1:
                name = text[index + 1 : end]
                if name:
                    if name not in props:
                        raise ValueError(f"Text template references unknown prop: {name}")
                    output.append(_display_value(props[name]))
                    index = end + 1
                    continue
        output.append(char)
        index += 1
    return "".join(output)


def _display_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return format(value, ".12g")
    if isinstance(value, (str, int)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class ResolvedMetadata(Record):
    width: Count
    height: Count
    fps: Rational
    duration_in_frames: Count
    background: Color
    seed: int


def resolve_props(
    scene: Scene, overrides: dict[str, JsonValue] | None = None
) -> dict[str, JsonValue]:
    """Validate input props against declarations and fill deterministic defaults."""
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        raise ValueError("Scene props must be a JSON object")
    unknown = sorted(set(overrides) - set(scene.props))
    if unknown:
        raise ValueError(f"Unknown scene prop: {unknown[0]}")
    resolved: dict[str, JsonValue] = {}
    for name, spec in scene.props.items():
        if name in overrides:
            value = validate_prop_value(spec, overrides[name])
        elif spec.required:
            raise ValueError(f"Missing required scene prop: {name}")
        else:
            value = validate_prop_value(spec, spec.default)
        resolved[name] = value
    return resolved


def effective_metadata(
    scene: Scene, props: dict[str, JsonValue] | None = None
) -> ResolvedMetadata:
    resolved = resolve_props(scene, props)
    width = scene.width
    height = scene.height
    fps = scene.fps
    duration = scene.duration_in_frames
    if scene.metadata.width is not None:
        width = int(resolved[scene.metadata.width])
    if scene.metadata.height is not None:
        height = int(resolved[scene.metadata.height])
    if scene.metadata.fps is not None:
        value = resolved[scene.metadata.fps]
        fps = Fraction(str(value)) if isinstance(value, float) else Fraction(value)
    if scene.metadata.duration_in_frames is not None:
        duration = int(resolved[scene.metadata.duration_in_frames])
    if width <= 0 or height <= 0 or fps <= 0 or duration <= 0:
        raise ValueError("Resolved scene metadata must be positive")
    return ResolvedMetadata(
        width=width,
        height=height,
        fps=fps,
        duration_in_frames=duration,
        background=scene.background,
        seed=scene.seed,
    )


def iter_layers(layers: tuple[Layer, ...]):
    yield from _walk_layers(layers)


def layer_by_id(scene: Scene, layer_id: str) -> Layer:
    for layer in _walk_layers(scene.layers):
        if layer.id == layer_id:
            return layer
    raise ValueError(f"Unknown scene layer: {layer_id}")


def validate_scene(data: Any) -> Scene:
    """Validate a version-1 document or migrate an unversioned legacy document."""
    if isinstance(data, Scene):
        return data
    if not isinstance(data, dict):
        raise ValueError("Scene document must be a JSON object")
    version = data.get("schema_version", 0)
    if version == 0:
        data = migrate_document(data)
    elif version != SCHEMA_VERSION:
        if isinstance(version, int) and version > SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported scene schema_version {version}; this build supports {SCHEMA_VERSION}"
            )
        raise ValueError(f"Invalid scene schema_version: {version!r}")
    return Scene.model_validate(data)


_LEGACY_EASE = {
    "ease-in": "in",
    "ease-out": "out",
    "ease-in-out": "in-out",
    "ease": "smooth",
}


def _legacy_prop_spec(value: Any) -> PropSpec:
    if isinstance(value, dict) and "type" in value:
        return PropSpec.model_validate(value)
    if isinstance(value, bool):
        return PropSpec(type="boolean", default=value)
    if isinstance(value, int):
        return PropSpec(type="integer", default=value)
    if isinstance(value, float):
        return PropSpec(type="number", default=value)
    if isinstance(value, str):
        try:
            normalized = normalize(value)
        except ValueError:
            return PropSpec(type="string", default=value)
        return PropSpec(type="color", default=normalized)
    if isinstance(value, list):
        return PropSpec(type="array", default=value)
    if isinstance(value, dict):
        return PropSpec(type="object", default=value)
    raise ValueError(f"Unsupported legacy prop default: {value!r}")


def _migrate_ease(value: Any) -> Any:
    if isinstance(value, str) and value in _LEGACY_EASE:
        return _LEGACY_EASE[value]
    return value


def _migrate_keys(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    if "frame" in result and "at" not in result:
        result["at"] = result.pop("frame")
    if "easing" in result and "ease" not in result:
        result["ease"] = _migrate_ease(result.pop("easing"))
    if "ease" in result:
        result["ease"] = _migrate_ease(result["ease"])
    return result


def _migrate_layer(layer: Any) -> Any:
    if isinstance(layer, list):
        return [_migrate_layer(item) for item in layer]
    if not isinstance(layer, dict):
        return layer
    result = dict(layer)
    if "type" in result and "kind" not in result:
        result["kind"] = result.pop("type")
    if result.get("kind") == "box":
        result["kind"] = "rect"
    if "offset" in result and "from_frame" not in result:
        result["from_frame"] = result.pop("offset")
    if "length" in result and "duration_in_frames" not in result:
        result["duration_in_frames"] = result.pop("length")
    if "trim" in result and "trim_start" not in result:
        result["trim_start"] = result.pop("trim")
    for key in ("children",):
        if key in result:
            result[key] = _migrate_layer(result[key])
    if "items" in result:
        items = []
        for item in result["items"]:
            if isinstance(item, dict) and "layer" in item:
                item = {**item, "layer": _migrate_layer(item["layer"])}
            items.append(item)
        result["items"] = items
    if "scene" in result and isinstance(result["scene"], dict):
        result["scene"] = migrate_document(result["scene"])
    for key in ("fill", "stroke", "color"):
        value = result.get(key)
        if isinstance(value, dict) and "keys" in value:
            result[key] = {
                **value,
                "kind": value.get("kind", "color_track"),
                "keys": [_migrate_keys(k) for k in value["keys"]],
            }
    for key in (
        "trim_start",
        "trim_end",
        "progress",
        "x",
        "y",
        "scale",
        "rotation",
        "opacity",
    ):
        value = result.get(key)
        if isinstance(value, dict) and "keys" in value:
            result[key] = {
                **value,
                "kind": value.get("kind", "track"),
                "keys": [_migrate_keys(k) for k in value["keys"]],
            }
    transform = result.get("transform")
    if isinstance(transform, dict):
        migrated = dict(transform)
        for key in ("x", "y", "scale", "rotation", "opacity"):
            value = migrated.get(key)
            if isinstance(value, dict) and "keys" in value:
                migrated[key] = {
                    **value,
                    "kind": value.get("kind", "track"),
                    "keys": [_migrate_keys(k) for k in value["keys"]],
                }
        result["transform"] = migrated
    return result


def migrate_document(data: dict[str, Any]) -> dict[str, Any]:
    """Return a canonical version-1 document without mutating the input."""
    if not isinstance(data, dict):
        raise ValueError("Scene document must be a JSON object")
    version = data.get("schema_version", 0)
    if version == SCHEMA_VERSION:
        return json.loads(json.dumps(data))
    if version not in (0, None):
        raise ValueError(f"Unsupported scene schema_version: {version!r}")
    result = {k: v for k, v in data.items() if k != "schema_version"}
    fps = result.get("fps", 30)
    try:
        fps_fraction = Fraction(str(fps)) if not isinstance(fps, bool) else None
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("Invalid fps in legacy scene") from exc
    if fps_fraction is None or fps_fraction <= 0:
        raise ValueError("Legacy scene fps must be positive")
    if "duration" in result and "duration_in_frames" not in result:
        seconds = result.pop("duration")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float, str)):
            raise ValueError("Legacy scene duration must be seconds")
        frames = round(Fraction(str(seconds)) * fps_fraction)
        if frames <= 0:
            raise ValueError("Legacy scene duration must round to at least one frame")
        result["duration_in_frames"] = frames
    props = result.get("props")
    if isinstance(props, dict) and props and not all(
        isinstance(value, dict) and "type" in value for value in props.values()
    ):
        result["props"] = {name: _legacy_prop_spec(value) for name, value in props.items()}
    if "layers" in result:
        result["layers"] = [_migrate_layer(layer) for layer in result["layers"]]
    if "assets" in result:
        assets = []
        for asset in result["assets"]:
            if isinstance(asset, dict):
                asset = dict(asset)
                if "type" in asset and "kind" not in asset:
                    asset["kind"] = asset.pop("type")
            assets.append(asset)
        result["assets"] = assets
    if "metadata" in result and isinstance(result["metadata"], dict):
        legacy = result["metadata"]
        mapping = {
            "width_prop": "width",
            "height_prop": "height",
            "fps_prop": "fps",
            "duration_prop": "duration_in_frames",
        }
        result["metadata"] = {
            mapping.get(key, key): value for key, value in legacy.items()
        }
    result["schema_version"] = SCHEMA_VERSION
    return result


def load_scene(path: Path | str) -> Scene:
    """Read and validate a scene JSON document without executing anything."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid scene JSON in {source}: {exc}") from exc
    return validate_scene(data)


def canonical_scene_json(scene: Scene) -> str:
    """Stable compact JSON. Integral floats match JavaScript JSON.stringify."""
    data = _normalize_numbers(scene.model_dump(mode="json"))
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_numbers(value: Any) -> Any:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Scene documents must not contain non-finite values")
        if value == 0:
            return 0
        if value.is_integer() and abs(value) < 1e15:
            return int(value)
        return value
    if isinstance(value, dict):
        return {key: _normalize_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_numbers(item) for item in value]
    return value


def dump_scene(scene: Scene, path: Path | str) -> Path:
    """Write canonical JSON atomically, creating parent directories."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(canonical_scene_json(scene) + "\n", encoding="utf8")
    temporary.replace(target)
    return target


def save_scene(scene: Scene, path: Path | str) -> Path:
    return dump_scene(scene, path)


def migrate_file(path: Path | str, output: Path | str | None = None) -> Scene:
    """Read a legacy or current scene document, migrate and write the result."""
    source = Path(path)
    data = json.loads(source.read_text(encoding="utf8"))
    migrated = migrate_document(data)
    scene = validate_scene(migrated)
    target = Path(output) if output is not None else source
    if output is not None or data.get("schema_version", 0) != SCHEMA_VERSION:
        dump_scene(scene, target)
    return scene


class SceneSummary(Record):
    id: SceneId
    title: str = ""
    folder: str = ""
    path: str
    width: int = 0
    height: int = 0
    fps: str = "30"
    duration_in_frames: int = 0
    props: tuple[str, ...] = ()
    layer_count: int = 0
    schema_version: int = SCHEMA_VERSION
    error: str | None = None


class SceneRegistry:
    """Read-only discovery of scene JSON documents under one or more roots.

    Invalid documents are reported with a reason and never break discovery.
    """

    def __init__(self, roots: list[Path | str] | tuple[Path | str, ...] = ()):
        self.roots = [Path(root) for root in roots]

    def scan(self, pattern: str = "*.scene.json") -> list[SceneSummary]:
        found: list[SceneSummary] = []
        seen_paths: set[Path] = set()
        for root in self.roots:
            if not root.is_dir():
                continue
            for path in sorted(root.rglob(pattern)):
                resolved = path.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                found.append(self._summary(resolved, root))
        return sorted(found, key=lambda item: (item.folder, item.id, item.path))

    def _summary(self, path: Path, root: Path) -> SceneSummary:
        try:
            scene = load_scene(path)
            metadata = effective_metadata(scene)
            return SceneSummary(
                id=scene.id,
                title=scene.title,
                folder=scene.folder,
                path=str(path.relative_to(root.resolve())),
                width=metadata.width,
                height=metadata.height,
                fps=str(metadata.fps),
                duration_in_frames=metadata.duration_in_frames,
                props=tuple(sorted(scene.props)),
                layer_count=len(list(iter_layers(scene.layers))),
                schema_version=scene.schema_version,
            )
        except (ValueError, OSError) as exc:
            return SceneSummary(
                id=path.stem,
                path=str(path.relative_to(root.resolve())),
                error=str(exc),
            )

    def open(self, identifier: str) -> Scene:
        matches = [item for item in self.scan() if item.id == identifier and not item.error]
        if not matches:
            raise ValueError(f"Unknown scene: {identifier}")
        if len(matches) > 1:
            raise ValueError(f"Ambiguous scene ID: {identifier}")
        root = next(root for root in self.roots if (root / matches[0].path).exists())
        return load_scene(root / matches[0].path)

    def folders(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for item in self.scan():
            if item.error is None:
                result.setdefault(item.folder, []).append(item.id)
        return {folder: sorted(ids) for folder, ids in sorted(result.items())}


_FORWARD_MODELS = (
    SeriesEntry,
    TransitionEntry,
    GroupLayer,
    SequenceLayer,
    LoopLayer,
    FreezeLayer,
    TimeRemapLayer,
    SeriesLayer,
    TransitionSeriesLayer,
    SceneLayer,
    Scene,
)
for _model in _FORWARD_MODELS:
    _model.model_rebuild()
