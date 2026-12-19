"""Typed parameters for dialogue.room_tone_bridge."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    min_gap_frames: int = Field(
        default=1,
        ge=1,
        le=100000,
        description="Minimum free gap in frames to fill with room tone.",
        json_schema_extra={"unit": "frames"},
    )
    fade_frames: int = Field(
        default=2,
        ge=0,
        le=240,
        description="Fade-in and fade-out length on each generated room-tone clip.",
        json_schema_extra={"unit": "frames"},
    )
    level_db: float = Field(
        default=0.0,
        ge=-60.0,
        le=24.0,
        description="Clip gain applied to the generated room-tone bed.",
        json_schema_extra={"unit": "dB"},
    )
