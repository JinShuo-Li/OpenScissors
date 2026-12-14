"""Text and timing are portable. Styles are stored independently by name."""

from pathlib import Path
from typing import Annotated

import pysubs2 as subs
from pydantic import Field

from .timing import Clock, Count, FrameRange, Record


class Style(Record):
    name: str = Field(default="Default", pattern="^[a-zA-Z0-9_-]+$")
    font: str = Field(default="Arial", pattern=r"^[^,\r\n]+$")
    size: Count = 48
    color: Annotated[str, Field(pattern=r"^#[a-fA-F0-9]{6}$")] = "#FFFFFF"
    bold: bool = False
    alignment: int = Field(default=2, ge=1, le=9)
    margin: int = Field(default=28, ge=0)
    outline: float = Field(default=2, ge=0, le=30)


class Cue(Record):
    span: FrameRange
    text: str = Field(min_length=1)
    style: str = "Default"
    speaker: str = Field(default="", pattern=r"^[^,\r\n]*$")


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


def encode(seq, fmt: str, *, burn_start: int | None = None) -> str:
    if fmt not in ("ass", "srt", "vtt"):
        raise ValueError("Choose an ASS, SRT or VTT path")
    data = subs.SSAFile()
    data.info.update(PlayResX=str(seq.width), PlayResY=str(seq.height))
    for style in seq.styles:
        rgb = bytes.fromhex(style.color[1:])
        data.styles[style.name] = subs.SSAStyle(
            fontname=style.font,
            fontsize=style.size,
            primarycolor=subs.Color(*rgb),
            bold=style.bold,
            alignment=subs.Alignment(style.alignment),
            marginv=style.margin,
            outline=style.outline,
            shadow=0,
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
        line.plaintext = cue.text
        data.append(line)
    return data.to_string(fmt)
