"""Typed parameters for captions.lyrics."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    style_name: str = Field(
        default="Lyrics",
        pattern="^[a-zA-Z0-9_-]+$",
        description="Generated lyric caption style name.",
    )
    cue_prefix: str = Field(
        default="lyric",
        pattern="^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$",
        description="Prefix used for deterministic lyric cue IDs.",
    )
    beats_per_line: int = Field(
        default=2,
        ge=1,
        le=32,
        description="Number of beat intervals assigned to each lyric line.",
    )
    source: Literal["auto", "cues", "observations"] = Field(
        default="auto",
        description="Line source when inputs.lines is absent; auto prefers existing cues.",
    )
    max_gap_ms: int = Field(
        default=700,
        ge=0,
        le=10000,
        description="Group observation words into lines across pauses up to this gap.",
    )
    max_duration_ms: int = Field(
        default=4000,
        ge=200,
        le=60000,
        description="Maximum observation line duration before splitting.",
    )
    max_words: int = Field(
        default=12,
        ge=1,
        le=100,
        description="Maximum observation words per line before splitting.",
    )
    split_on_punctuation: bool = Field(
        default=True,
        description="Split observation lines after sentence-ending punctuation.",
    )
    split_speakers: bool = Field(
        default=True,
        description="Split observation lines when observation speakers change.",
    )
