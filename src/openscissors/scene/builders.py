"""Python authoring builders for version-1 native scene records.

The functions are thin typed constructors: every result is a validated schema
record, and the same document can be authored by the TypeScript SDK.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from ..animation import Bezier, Ease, Spring
from ..effects import Card, CardText
from ..timing import Rational
from .schema import (
    DEFAULT_BOX,
    FULL_BOX,
    TEXT_BOX,
    AnimatedImageLayer,
    AudioLayer,
    Box,
    CaptionsLayer,
    CardLayer,
    ChartLayer,
    ChartPoint,
    ColorKey,
    ColorTrack,
    DynamicMetadata,
    EllipseLayer,
    FreezeLayer,
    Gradient,
    GradientStop,
    GroupLayer,
    ImageLayer,
    LoopLayer,
    NoiseValue,
    NumberTrack,
    ParticleState,
    PathLayer,
    PropSpec,
    RandomValue,
    RectLayer,
    Scene,
    SceneAsset,
    SceneCaption,
    SceneLayer,
    SceneMask,
    SceneTransition,
    SequenceLayer,
    SeriesEntry,
    SeriesLayer,
    SimulationCheckpoint,
    SimulationLayer,
    SolidLayer,
    SpectrumLayer,
    SvgLayer,
    TextLayer,
    TimeRemapLayer,
    TrackKey,
    Transform,
    TransitionEntry,
    TransitionSeriesLayer,
    VideoLayer,
    WaveformLayer,
)

ColorLike = str | ColorTrack | dict[str, Any]
NumberLike = int | float | NumberTrack | NoiseValue | RandomValue | dict[str, Any]
PaintLike = ColorLike | Gradient | dict[str, Any]


def _rational(value: Rational | int | float | str) -> Fraction:
    if isinstance(value, Fraction):
        return value
    return Fraction(str(value))


def _base(
    id: str,
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> dict[str, Any]:
    return {
        "id": id,
        "enabled": enabled,
        "from_frame": from_frame,
        "duration_in_frames": duration_in_frames,
        "trim_start": trim_start,
    }


def _visual(
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> dict[str, Any]:
    return {
        "transform": transform if transform is not None else Transform(),
        "mask": mask,
        "blend": blend,
    }


def box(
    x: float = 0.0, y: float = 0.0, width: float = 1.0, height: float = 1.0
) -> Box:
    return Box(x=x, y=y, width=width, height=height)


def transform(
    *,
    x: NumberLike = 0.5,
    y: NumberLike = 0.5,
    scale: NumberLike = 1.0,
    rotation: NumberLike = 0.0,
    opacity: NumberLike = 1.0,
    anchor_x: NumberLike = 0.5,
    anchor_y: NumberLike = 0.5,
) -> Transform:
    return Transform(
        x=x,
        y=y,
        scale=scale,
        rotation=rotation,
        opacity=opacity,
        anchor_x=anchor_x,
        anchor_y=anchor_y,
    )


def mask(
    *,
    shape: str = "ellipse",
    x: NumberLike = 0.5,
    y: NumberLike = 0.5,
    width: NumberLike = 0.25,
    height: NumberLike = 0.25,
    feather: float = 0.0,
    invert: bool = False,
) -> SceneMask:
    return SceneMask(
        shape=shape,
        x=x,
        y=y,
        width=width,
        height=height,
        feather=feather,
        invert=invert,
    )


def track(
    keys: list[tuple[float, NumberLike]] | tuple[tuple[float, NumberLike], ...],
    *,
    extrapolate: str = "clamp",
) -> NumberTrack:
    return NumberTrack(
        keys=tuple(
            key
            if isinstance(key, TrackKey)
            else TrackKey(at=key[0], value=key[1], ease=key[2] if len(key) > 2 else "linear")
            for key in keys
        ),
        extrapolate=extrapolate,
    )


def color_track(
    keys: list[tuple[float, ColorLike]] | tuple[tuple[float, ColorLike], ...],
    *,
    extrapolate: str = "clamp",
) -> ColorTrack:
    return ColorTrack(
        keys=tuple(
            key
            if isinstance(key, ColorKey)
            else ColorKey(at=key[0], value=key[1], ease=key[2] if len(key) > 2 else "linear")
            for key in keys
        ),
        extrapolate=extrapolate,
    )


def noise(
    *,
    seed: int = 0,
    amplitude: float = 1.0,
    frequency: float = 1.0,
    octaves: int = 1,
    offset: float = 0.0,
) -> NoiseValue:
    return NoiseValue(
        seed=seed,
        amplitude=amplitude,
        frequency=frequency,
        octaves=octaves,
        offset=offset,
    )


def random_value(
    *,
    seed: int = 0,
    minimum: float = 0.0,
    maximum: float = 1.0,
    every: int = 1,
) -> RandomValue:
    return RandomValue(seed=seed, minimum=minimum, maximum=maximum, every=every)


def linear_gradient(
    stops: list[tuple[float, ColorLike]] | tuple[tuple[float, ColorLike], ...],
    *,
    angle: float = 0.0,
    center: tuple[float, float] = (0.5, 0.5),
    radius: float = 0.5,
) -> Gradient:
    return Gradient(
        kind="linear",
        angle=angle,
        stops=tuple(
            stop if isinstance(stop, GradientStop) else GradientStop(offset=stop[0], color=stop[1])
            for stop in stops
        ),
        center=center,
        radius=radius,
    )


def radial_gradient(
    stops: list[tuple[float, ColorLike]] | tuple[tuple[float, ColorLike], ...],
    *,
    angle: float = 0.0,
    center: tuple[float, float] = (0.5, 0.5),
    radius: float = 0.5,
) -> Gradient:
    return Gradient(
        kind="radial",
        angle=angle,
        stops=tuple(
            stop if isinstance(stop, GradientStop) else GradientStop(offset=stop[0], color=stop[1])
            for stop in stops
        ),
        center=center,
        radius=radius,
    )


def bezier(*, x1: float, y1: float, x2: float, y2: float) -> Bezier:
    return Bezier(x1=x1, y1=y1, x2=x2, y2=y2)


def spring(
    *,
    stiffness: float = 150,
    damping: float = 18,
    mass: float = 1,
    seconds: float = 1,
    clamp: bool = False,
) -> Spring:
    return Spring(
        stiffness=stiffness,
        damping=damping,
        mass=mass,
        seconds=seconds,
        clamp=clamp,
    )


def prop(
    type: str = "string",
    *,
    default: Any = None,
    required: bool = False,
    description: str = "",
    choices: tuple[Any, ...] = (),
    minimum: float | None = None,
    maximum: float | None = None,
    item_type: str | None = None,
) -> PropSpec:
    return PropSpec(
        type=type,
        default=default,
        required=required,
        description=description,
        choices=choices,
        minimum=minimum,
        maximum=maximum,
        item_type=item_type,
    )


def asset(
    id: str,
    path: str,
    *,
    kind: str = "image",
    fingerprint: str | None = None,
    label: str = "",
) -> SceneAsset:
    return SceneAsset(
        id=id, kind=kind, path=path, fingerprint=fingerprint, label=label
    )


def metadata(
    *,
    width: str | None = None,
    height: str | None = None,
    fps: str | None = None,
    duration_in_frames: str | None = None,
) -> DynamicMetadata:
    return DynamicMetadata(
        width=width,
        height=height,
        fps=fps,
        duration_in_frames=duration_in_frames,
    )


def solid(
    id: str,
    *,
    color: ColorLike = "#000000",
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> SolidLayer:
    return SolidLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        color=color,
    )


def rect(
    id: str,
    *,
    box: Box | dict[str, Any] = DEFAULT_BOX,
    radius: float = 0.0,
    fill: PaintLike | None = "#FFFFFF",
    stroke: ColorLike | None = None,
    stroke_width: float = 0.0,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> RectLayer:
    return RectLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        box=box,
        radius=radius,
        fill=fill,
        stroke=stroke,
        stroke_width=stroke_width,
    )


def ellipse(
    id: str,
    *,
    box: Box | dict[str, Any] = DEFAULT_BOX,
    fill: PaintLike | None = "#FFFFFF",
    stroke: ColorLike | None = None,
    stroke_width: float = 0.0,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> EllipseLayer:
    return EllipseLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        box=box,
        fill=fill,
        stroke=stroke,
        stroke_width=stroke_width,
    )


def path(
    id: str,
    d: str,
    *,
    box: Box | dict[str, Any] = FULL_BOX,
    view_box: tuple[float, float, float, float] = (0.0, 0.0, 100.0, 100.0),
    preserve_aspect: bool = True,
    fill: PaintLike | None = None,
    stroke: ColorLike | None = "#FFFFFF",
    stroke_width: float = 0.01,
    trim_start: NumberLike = 0.0,
    trim_end: NumberLike = 1.0,
    linecap: str = "butt",
    linejoin: str = "round",
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> PathLayer:
    base_fields = _base(
        id,
        enabled=enabled,
        from_frame=from_frame,
        duration_in_frames=duration_in_frames,
    )
    # PathLayer overrides LayerBase.trim_start with its normalized path trim.
    base_fields.pop("trim_start")
    return PathLayer(
        **base_fields,
        **_visual(transform=transform, mask=mask, blend=blend),
        d=d,
        box=box,
        view_box=view_box,
        preserve_aspect=preserve_aspect,
        fill=fill,
        stroke=stroke,
        stroke_width=stroke_width,
        trim_start=trim_start,
        trim_end=trim_end,
        linecap=linecap,
        linejoin=linejoin,
    )


def svg(
    id: str,
    markup: str,
    *,
    box: Box | dict[str, Any] = FULL_BOX,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> SvgLayer:
    return SvgLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        markup=markup,
        box=box,
    )


def card_text(
    text: str = "",
    *,
    font_file: str | None = None,
    size: float = 0.08,
    color: ColorLike = "#FFFFFF",
    weight: str = "regular",
    align: str = "left",
    leading: float = 1.2,
) -> CardText:
    return CardText(
        text=text,
        font_file=font_file,
        size=size,
        color=color,
        weight=weight,
        align=align,
        leading=leading,
    )


def card_style(
    *,
    box: tuple[float, float, float, float] = (0.05, 0.05, 0.9, 0.9),
    radius: float = 0.03,
    fill: ColorLike = "#000000CC",
    gradient: tuple[ColorLike, ColorLike] | None = None,
    border: ColorLike = "#00000000",
    border_width: float = 0.0,
    padding: float = 0.06,
    lines: tuple[CardText, ...] = (),
) -> Card:
    return Card(
        box=box,
        radius=radius,
        fill=fill,
        gradient=gradient,
        border=border,
        border_width=border_width,
        padding=padding,
        lines=lines,
    )


def card(
    id: str,
    card: Card | dict[str, Any] | None = None,
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> CardLayer:
    return CardLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        card=card if card is not None else Card(),
    )


def text(
    id: str,
    text: str = "",
    *,
    box: Box | dict[str, Any] = TEXT_BOX,
    font_family: str = "Arial",
    font_file: str | None = None,
    font_index: int = 0,
    size: float = 0.08,
    weight: int = 400,
    italic: bool = False,
    line_height: float = 1.2,
    letter_spacing: float = 0.0,
    color: ColorLike = "#FFFFFF",
    align: str = "left",
    valign: str = "top",
    wrap: bool = True,
    fit: str = "none",
    outline: float = 0.0,
    outline_color: ColorLike = "#000000",
    shadow: float = 0.0,
    shadow_color: ColorLike = "#00000080",
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> TextLayer:
    return TextLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        text=text,
        box=box,
        font_family=font_family,
        font_file=font_file,
        font_index=font_index,
        size=size,
        weight=weight,
        italic=italic,
        line_height=line_height,
        letter_spacing=letter_spacing,
        color=color,
        align=align,
        valign=valign,
        wrap=wrap,
        fit=fit,
        outline=outline,
        outline_color=outline_color,
        shadow=shadow,
        shadow_color=shadow_color,
    )


def caption(
    text: str,
    start_frame: int,
    end_frame: int,
    *,
    font: str = "Arial",
    font_file: str | None = None,
    font_index: int = 0,
    size: float = 0.055,
    color: ColorLike = "#FFFFFF",
    weight: int = 700,
    italic: bool = False,
    underline: bool = False,
    strikeout: bool = False,
    spacing: float = 0.0,
    scale_x: float = 100.0,
    scale_y: float = 100.0,
    angle: float = 0.0,
    outline: float = 0.002,
    outline_color: ColorLike = "#000000",
    shadow: float = 0.0,
    shadow_color: ColorLike = "#00000080",
    box: bool = False,
    alignment: int = 2,
    position: tuple[float, float] | None = None,
    margin: float = 0.05,
    fade_ms: tuple[int, int] = (0, 0),
) -> SceneCaption:
    return SceneCaption(
        text=text,
        start_frame=start_frame,
        end_frame=end_frame,
        font=font,
        font_file=font_file,
        font_index=font_index,
        size=size,
        color=color,
        weight=weight,
        italic=italic,
        underline=underline,
        strikeout=strikeout,
        spacing=spacing,
        scale_x=scale_x,
        scale_y=scale_y,
        angle=angle,
        outline=outline,
        outline_color=outline_color,
        shadow=shadow,
        shadow_color=shadow_color,
        box=box,
        alignment=alignment,
        position=position,
        margin=margin,
        fade_ms=fade_ms,
    )


def captions(
    id: str,
    cues: tuple[SceneCaption, ...] | list[SceneCaption],
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> CaptionsLayer:
    return CaptionsLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        cues=tuple(cues),
    )


def image(
    id: str,
    asset: str,
    *,
    fit: str = "contain",
    box: Box | dict[str, Any] = FULL_BOX,
    interpolation: str = "bilinear",
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> ImageLayer:
    return ImageLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        asset=asset,
        fit=fit,
        box=box,
        interpolation=interpolation,
    )


def animated_image(
    id: str,
    asset: str,
    *,
    fit: str = "contain",
    box: Box | dict[str, Any] = FULL_BOX,
    loop: bool = True,
    playback_rate: float = 1.0,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> AnimatedImageLayer:
    return AnimatedImageLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        asset=asset,
        fit=fit,
        box=box,
        loop=loop,
        playback_rate=playback_rate,
    )


def video(
    id: str,
    asset: str,
    *,
    fit: str = "contain",
    box: Box | dict[str, Any] = FULL_BOX,
    source_start: Rational | int | float | str = 0,
    play_audio: bool = True,
    volume: float = 1.0,
    loop: bool = False,
    sampling: str = "nearest",
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> VideoLayer:
    return VideoLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        asset=asset,
        fit=fit,
        box=box,
        source_start=_rational(source_start),
        play_audio=play_audio,
        volume=volume,
        loop=loop,
        sampling=sampling,
    )


def audio(
    id: str,
    asset: str,
    *,
    source_start: Rational | int | float | str = 0,
    volume: float = 1.0,
    fade_in_frames: int = 0,
    fade_out_frames: int = 0,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> AudioLayer:
    return AudioLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        asset=asset,
        source_start=_rational(source_start),
        volume=volume,
        fade_in_frames=fade_in_frames,
        fade_out_frames=fade_out_frames,
    )


def chart_point(label: str, value: float, color: ColorLike | None = None) -> ChartPoint:
    return ChartPoint(label=label, value=value, color=color)


def chart(
    id: str,
    *,
    chart: str = "bar",
    data: tuple[ChartPoint, ...] | list[ChartPoint] = (),
    data_from_prop: str | None = None,
    box: Box | dict[str, Any] = DEFAULT_BOX,
    title: str = "",
    colors: tuple[ColorLike, ...] | list[ColorLike] = ("#F3CB71", "#A9F2D4", "#F28F8F", "#8FB8F2", "#D6A7F2"),
    background: ColorLike = "#00000000",
    axis: bool = True,
    grid: bool = True,
    show_values: bool = False,
    font_family: str = "Arial",
    font_file: str | None = None,
    font_size: float = 0.03,
    text_color: ColorLike = "#FFFFFF",
    progress: NumberLike = 1.0,
    max_value: float | None = None,
    padding: float = 0.08,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> ChartLayer:
    return ChartLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        chart=chart,
        data=tuple(data),
        data_from_prop=data_from_prop,
        box=box,
        title=title,
        colors=tuple(colors),
        background=background,
        axis=axis,
        grid=grid,
        show_values=show_values,
        font_family=font_family,
        font_file=font_file,
        font_size=font_size,
        text_color=text_color,
        progress=progress,
        max_value=max_value,
        padding=padding,
    )


def waveform(
    id: str,
    asset: str,
    *,
    box: Box | dict[str, Any] = DEFAULT_BOX,
    color: ColorLike = "#A9F2D4",
    background: ColorLike = "#00000000",
    bars: int = 64,
    mode: str = "window",
    window_seconds: float = 1.0,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> WaveformLayer:
    return WaveformLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        asset=asset,
        box=box,
        color=color,
        background=background,
        bars=bars,
        mode=mode,
        window_seconds=window_seconds,
    )


def spectrum(
    id: str,
    asset: str,
    *,
    box: Box | dict[str, Any] = DEFAULT_BOX,
    color: ColorLike = "#F3CB71",
    background: ColorLike = "#00000000",
    bands: int = 32,
    window_seconds: float = 0.05,
    scale: str = "log",
    min_db: float = -72.0,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> SpectrumLayer:
    return SpectrumLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        asset=asset,
        box=box,
        color=color,
        background=background,
        bands=bands,
        window_seconds=window_seconds,
        scale=scale,
        min_db=min_db,
    )


def particle_state(x: float, y: float, vx: float, vy: float) -> ParticleState:
    return ParticleState(x=x, y=y, vx=vx, vy=vy)


def simulation_checkpoint(
    frame: int, state: tuple[ParticleState, ...] | list[ParticleState], config_digest: str
) -> SimulationCheckpoint:
    return SimulationCheckpoint(frame=frame, state=tuple(state), config_digest=config_digest)


def simulation(
    id: str,
    *,
    seed: int = 0,
    count: int = 16,
    gravity: float = 2.0,
    restitution: float = 0.75,
    radius: float = 0.012,
    color: ColorLike = "#FFFFFF",
    colors: tuple[ColorLike, ...] | list[ColorLike] = (),
    preroll: int | None = None,
    checkpoint: SimulationCheckpoint | dict[str, Any] | None = None,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> SimulationLayer:
    return SimulationLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        seed=seed,
        count=count,
        gravity=gravity,
        restitution=restitution,
        radius=radius,
        color=color,
        colors=tuple(colors),
        preroll=preroll,
        checkpoint=checkpoint,
    )


def group(
    id: str,
    children: tuple[Any, ...] | list[Any] = (),
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> GroupLayer:
    return GroupLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        children=tuple(children),
    )


def sequence(
    id: str,
    children: tuple[Any, ...] | list[Any] = (),
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> SequenceLayer:
    return SequenceLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        children=tuple(children),
    )


def loop(
    id: str,
    children: tuple[Any, ...] | list[Any],
    *,
    loop_duration_in_frames: int,
    times: int | None = None,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> LoopLayer:
    return LoopLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        children=tuple(children),
        loop_duration_in_frames=loop_duration_in_frames,
        times=times,
    )


def freeze(
    id: str,
    children: tuple[Any, ...] | list[Any],
    *,
    frame: int,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> FreezeLayer:
    return FreezeLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        children=tuple(children),
        frame=frame,
    )


def time_remap(
    id: str,
    children: tuple[Any, ...] | list[Any],
    *,
    mapping: NumberTrack | dict[str, Any],
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> TimeRemapLayer:
    return TimeRemapLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        children=tuple(children),
        mapping=mapping,
    )


def series_entry(layer: Any, duration_in_frames: int) -> SeriesEntry:
    return SeriesEntry(layer=layer, duration_in_frames=duration_in_frames)


def transition_series_entry(
    layer: Any,
    duration_in_frames: int,
    *,
    transition: SceneTransition | dict[str, Any] | None = None,
) -> TransitionEntry:
    return TransitionEntry(
        layer=layer, duration_in_frames=duration_in_frames, transition=transition
    )


def series(
    id: str,
    items: tuple[SeriesEntry, ...] | list[SeriesEntry],
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> SeriesLayer:
    return SeriesLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        items=tuple(items),
    )


def transition(
    *,
    kind: str = "dissolve",
    duration_in_frames: int,
    direction: str = "left",
    ease: Ease = "linear",
    color: ColorLike = "#000000",
) -> SceneTransition:
    return SceneTransition(
        kind=kind,
        duration_in_frames=duration_in_frames,
        direction=direction,
        ease=ease,
        color=color,
    )


def transition_series(
    id: str,
    items: tuple[TransitionEntry, ...] | list[TransitionEntry],
    *,
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
) -> TransitionSeriesLayer:
    return TransitionSeriesLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        items=tuple(items),
    )


def nested_scene(
    id: str,
    scene: Scene | dict[str, Any],
    *,
    props: dict[str, Any] | None = None,
    box: Box | dict[str, Any] | None = None,
    fit: str = "contain",
    enabled: bool = True,
    from_frame: int = 0,
    duration_in_frames: int | None = None,
    trim_start: int = 0,
    transform: Transform | dict[str, Any] | None = None,
    mask: SceneMask | dict[str, Any] | None = None,
    blend: str = "normal",
) -> SceneLayer:
    return SceneLayer(
        **_base(
            id,
            enabled=enabled,
            from_frame=from_frame,
            duration_in_frames=duration_in_frames,
            trim_start=trim_start,
        ),
        **_visual(transform=transform, mask=mask, blend=blend),
        scene=scene,
        props=props or {},
        box=box if box is not None else Box(x=0.0, y=0.0, width=1.0, height=1.0),
        fit=fit,
    )


def scene(
    id: str,
    *,
    title: str = "",
    folder: str = "",
    width: int = 1280,
    height: int = 720,
    fps: Rational | int | float | str = 30,
    duration_in_frames: int = 90,
    background: ColorLike = "#000000",
    seed: int = 0,
    props: dict[str, PropSpec | dict[str, Any]] | None = None,
    metadata: DynamicMetadata | dict[str, Any] | None = None,
    assets: tuple[SceneAsset, ...] | list[SceneAsset] = (),
    layers: tuple[Any, ...] | list[Any] = (),
) -> Scene:
    """Validate and return a complete scene record."""
    return Scene(
        id=id,
        title=title,
        folder=folder,
        width=width,
        height=height,
        fps=_rational(fps),
        duration_in_frames=duration_in_frames,
        background=background,
        seed=seed,
        props=props or {},
        metadata=metadata if metadata is not None else DynamicMetadata(),
        assets=tuple(assets),
        layers=tuple(layers),
    )
