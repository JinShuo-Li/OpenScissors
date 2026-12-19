"""Text and timing are portable. Styles are stored independently by name."""

import shutil
from pathlib import Path
from typing import Annotated, Self

import pysubs2 as subs
from fontTools.ttLib import TTFont, TTLibError
from pydantic import Field, model_validator

from .colors import Color, rgba
from .timing import Clock, Count, Frame, FrameRange, Rational, Record

ReferenceId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")]


class CueWord(Record):
    """A source-word provenance link preserved on generated captions."""

    observation: ReferenceId
    asset: ReferenceId
    start: Rational = Field(ge=0)
    end: Rational = Field(ge=0)
    text: str = ""

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if self.end <= self.start:
            raise ValueError("Cue word links require end after start")
        return self


class Style(Record):
    name: str = Field(default="Default", pattern="^[a-zA-Z0-9_-]+$")
    font: str = Field(default="Arial", pattern=r"^[^,\r\n]+$")
    size: Count = 48
    color: Color = "#FFFFFF"
    font_file: str | None = None
    font_index: Frame = 0
    weight: int | None = Field(default=None, ge=1, le=1000)
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strikeout: bool = False
    spacing: float = Field(default=0, ge=-100, le=500)
    scale_x: float = Field(default=100, gt=0, le=1000)
    scale_y: float = Field(default=100, gt=0, le=1000)
    angle: float = 0
    outline_color: Color = "#000000"
    shadow: float = Field(default=0, ge=0, le=100)
    shadow_color: Color = "#00000080"
    box: bool = False
    alignment: int = Field(default=2, ge=1, le=9)
    margin: int = Field(default=28, ge=0)
    margin_x: Frame = 0
    outline: float = Field(default=2, ge=0, le=30)


class Emphasis(Record):
    """A half-open run of Unicode code points inside cue text."""

    start: Frame
    end: Count
    style: str = Field(pattern="^[a-zA-Z0-9_-]+$")


class Cue(Record):
    emphasis: tuple[Emphasis, ...] = ()
    position: tuple[int, int] | None = None
    fade_ms: tuple[Frame, Frame] = (0, 0)
    source_words: tuple[CueWord, ...] = ()

    id: ReferenceId | None = None
    span: FrameRange
    text: str = Field(min_length=1)
    style: str = "Default"
    speaker: str = Field(default="", pattern=r"^[^,\r\n]*$")

    @model_validator(mode="after")
    def check_runs(self) -> Self:
        last = 0
        for part in self.emphasis:
            if not last <= part.start < part.end <= len(self.text):
                raise ValueError(
                    "Emphasis ranges must be ordered, disjoint and inside the text"
                )
            last = part.end
        return self


def font_family(style: Style, root: Path) -> str:
    if not style.font_file:
        return style.font
    path = (root / style.font_file).resolve(strict=True)
    if path.suffix.lower() not in {".ttf", ".otf", ".ttc", ".otc"}:
        raise ValueError("Provide a TrueType or OpenType font or collection")
    try:
        with TTFont(path, fontNumber=style.font_index, lazy=True) as face:
            family = face["name"].getBestFamilyName()
    except (TTLibError, KeyError, IndexError) as exc:
        raise ValueError(f"Invalid font or face index for {path}") from exc
    if not family or any(c in family for c in ",\r\n"):
        raise ValueError(f"Invalid font family in {path}")
    return family


def stage_fonts(seq, root: Path, directory: Path):
    directory.mkdir()
    for i, filename in enumerate(dict.fromkeys(s.font_file for s in seq.styles if s.font_file)):
        path = root / filename
        shutil.copyfile(path, directory / f"face{i}{path.suffix}")


def _ass_color(value):
    r, g, b, a = rgba(value)
    return subs.Color(r, g, b, 255 - a)


def _rich(cue, styles):
    def change(name):
        style = styles[name]
        weight = rf"\b{style.weight}" if style.weight is not None else ""
        return rf"{{\r{name}{weight}}}"

    def literal(s):
        return s.replace("{", r"\{").replace("}", r"\}").replace("\n", r"\N")

    result = ""
    if cue.position:
        result += rf"{{\pos({cue.position[0]},{cue.position[1]})}}"
    if any(cue.fade_ms):
        result += rf"{{\fad({cue.fade_ms[0]},{cue.fade_ms[1]})}}"
    if styles[cue.style].weight is not None:
        result += rf"{{\b{styles[cue.style].weight}}}"
    previous = 0
    for part in cue.emphasis:
        result += literal(cue.text[previous : part.start]) + change(part.style)
        result += literal(cue.text[part.start : part.end]) + change(cue.style)
        previous = part.end
    return result + literal(cue.text[previous:])


def read_cues(path: Path, clock: Clock, style: str = "Default") -> tuple[Cue, ...]:
    data = subs.load(str(path), encoding="utf-8-sig")
    cues = []
    for line in data:
        if line.is_comment or line.is_drawing or not line.plaintext.strip():
            continue
        start = max(0, round(clock.fps * line.start / 1000))
        end = max(start + 1, round(clock.fps * line.end / 1000))
        cues.append(
            Cue(
                span=FrameRange(start=start, end=end),
                text=line.plaintext,
                style=style,
                speaker=line.name,
            )
        )
    return tuple(cues)


def encode(seq, fmt: str, *, root: Path = Path("."), burn_start: int | None = None) -> str:
    if fmt not in ("ass", "srt", "vtt"):
        raise ValueError("Choose an ASS, SRT or VTT path")
    data = subs.SSAFile()
    data.info.update(PlayResX=str(seq.width), PlayResY=str(seq.height))
    styles = {s.name: s for s in seq.styles}
    for style in seq.styles:
        data.styles[style.name] = subs.SSAStyle(
            fontname=font_family(style, root) if fmt == "ass" else style.font,
            fontsize=style.size,
            primarycolor=_ass_color(style.color),
            outlinecolor=_ass_color(style.outline_color),
            backcolor=_ass_color(style.shadow_color),
            italic=style.italic,
            underline=style.underline,
            strikeout=style.strikeout,
            scalex=style.scale_x,
            scaley=style.scale_y,
            spacing=style.spacing,
            angle=style.angle,
            borderstyle=3 if style.box else 1,
            bold=style.bold,
            alignment=subs.Alignment(style.alignment),
            marginv=style.margin,
            marginl=style.margin_x,
            marginr=style.margin_x,
            outline=style.outline,
            shadow=style.shadow,
        )

    def timestamp(n):
        if burn_start is None:
            return round(n * 1000 / seq.fps)
        # ASS has centisecond resolution. Never round past the first intended frame.
        return max(0, (n - burn_start) * 100 // seq.fps) * 10

    for cue in seq.cues:
        if burn_start is not None and cue.span.end <= burn_start:
            continue
        line = subs.SSAEvent(
            start=timestamp(cue.span.start),
            end=timestamp(cue.span.end),
            style=cue.style,
            name=cue.speaker,
        )
        if fmt == "ass":
            line.text = _rich(cue, styles)
        else:
            line.plaintext = cue.text
        data.append(line)
    return data.to_string(fmt)
