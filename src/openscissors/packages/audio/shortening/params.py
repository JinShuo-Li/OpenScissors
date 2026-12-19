"""Typed parameters for audio.shortening. Units are part of the schema."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    target_end_frame: int | None = Field(
        default=None,
        ge=0,
        description="Absolute timeline frame where the shortened clip should end; must fall inside the original clip.",
        json_schema_extra={"unit": "frames"},
    )
    target_duration_frames: int | None = Field(
        default=None,
        gt=0,
        description="Alternative to target_end_frame: desired output length in frames, shorter than the original clip.",
        json_schema_extra={"unit": "frames"},
    )
    beats_per_phrase: int = Field(
        default=1,
        ge=1,
        le=64,
        description="Number of supplied or observed beats that form one melodic phrase.",
    )
    fallback_beat_frames: int = Field(
        default=0,
        ge=0,
        le=9600,
        description="Build an evenly spaced fallback beat grid of this many frames when no beats are available; 0 disables the grid fallback.",
        json_schema_extra={"unit": "frames"},
    )
    join_fade_frames: int = Field(
        default=2,
        ge=0,
        le=240,
        description="Fade length in frames applied around each new join between kept segments.",
        json_schema_extra={"unit": "frames"},
    )
    ripple: bool = Field(
        default=False,
        description="Shift later clips on the track earlier by the shortening amount.",
    )
