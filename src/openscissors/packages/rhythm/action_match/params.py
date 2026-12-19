"""Typed parameters for rhythm.action_match."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    search_frames: int = Field(
        default=12,
        ge=0,
        le=120,
        description="Maximum frames a cut may roll in either direction.",
        json_schema_extra={"unit": "frames"},
    )
    min_motion: float = Field(
        default=0.002,
        ge=0.0,
        le=1.0,
        description="Minimum normalized cross-cut motion energy for an automatic match.",
    )
