"""Typed parameters for dialogue.tighten."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    max_gap_ms: int = Field(
        default=800,
        ge=0,
        le=60000,
        description="Only gaps longer than this many milliseconds are eligible.",
        json_schema_extra={"unit": "ms"},
    )
    target_gap_ms: int = Field(
        default=380,
        ge=0,
        le=60000,
        description="Gap duration retained after tightening.",
        json_schema_extra={"unit": "ms"},
    )
    handle_ms: int = Field(
        default=190,
        ge=0,
        le=30000,
        description="Room-tone handle kept adjacent to the outgoing speech; remaining target gap pads the incoming side.",
        json_schema_extra={"unit": "ms"},
    )
    fade_ms: int = Field(
        default=20,
        ge=0,
        le=1000,
        description="Suggested room-tone or edit fade length reported in handles.",
        json_schema_extra={"unit": "ms"},
    )
    keep_speaker_handoffs: bool = Field(
        default=True,
        description="Do not tighten gaps where the speaker changes.",
    )
    keep_laughter: bool = Field(
        default=True,
        description="Do not tighten gaps adjacent to laughter markers.",
    )
    keep_breaths: bool = Field(
        default=True,
        description="Do not tighten gaps adjacent to breath markers.",
    )
    keep_marked_pauses: bool = Field(
        default=True,
        description="Keep gaps covered by protected ranges or pause markers.",
    )
    room_tone: bool = Field(
        default=True,
        description="Report room-tone handle suggestions for reviewed edits.",
    )
