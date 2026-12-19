"""Typed parameters for dialogue.pause_compress."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    min_pause_ms: int = Field(
        default=600,
        ge=0,
        le=600000,
        description="Only silence gaps at least this long are compressed.",
        json_schema_extra={"unit": "ms"},
    )
    target_pause_ms: int = Field(
        default=200,
        ge=0,
        le=60000,
        description="Remaining gap after compression.",
        json_schema_extra={"unit": "ms"},
    )
    handle_ms: int = Field(
        default=100,
        ge=0,
        le=5000,
        description="Room around the speech edges retained inside the target pause.",
        json_schema_extra={"unit": "ms"},
    )
    fade_ms: int = Field(
        default=15,
        ge=0,
        le=500,
        description="Suggested audio fade length at new cut edges.",
        json_schema_extra={"unit": "ms"},
    )
    compress_speaker_handoffs: bool = Field(
        default=True,
        description="Compress pauses between different speakers.",
    )
    respect_markers: bool = Field(
        default=True,
        description="Skip gaps containing timeline markers.",
    )
