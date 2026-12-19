"""Typed parameters for rhythm.beat_montage."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    beats_per_shot: int = Field(
        default=1,
        ge=1,
        le=16,
        description="Number of beat intervals covered by each montage shot.",
    )
    start_beat_index: int = Field(
        default=0,
        ge=0,
        description="Index into the sorted beat list where the montage begins.",
    )
    max_shots: int = Field(
        default=0,
        ge=0,
        le=10000,
        description="Optional shot cap; zero means use every complete interval.",
    )
    min_shot_frames: int = Field(
        default=1,
        ge=1,
        le=10000,
        description="Skip intervals shorter than this many frames.",
    )
