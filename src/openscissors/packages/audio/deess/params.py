"""Typed parameters for audio.deess. Units are part of the schema."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    attenuation_db: float = Field(
        default=4.0,
        ge=0.0,
        le=12.0,
        description="High-shelf attenuation in decibels layered onto the original track EQ.",
        json_schema_extra={"unit": "dB"},
    )
