"""Typed parameters for audio.duck. Units are part of the schema."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    lead_ms: int = Field(
        default=100,
        ge=0,
        le=10000,
        description="Start reducing music this many milliseconds before speech.",
        json_schema_extra={"unit": "ms"},
    )
    lookahead_ms: int | None = Field(
        default=None,
        ge=0,
        le=10000,
        description="Optional alias for lead_ms used by some editorial briefs.",
        json_schema_extra={"unit": "ms"},
    )
    attack_ms: int = Field(
        default=80,
        gt=0,
        le=10000,
        description="Linear ramp from unity to the ducked level.",
        json_schema_extra={"unit": "ms"},
    )
    reduction_db: float = Field(
        default=8.0,
        ge=0,
        le=100,
        description="Maximum music reduction in decibels below its existing gain.",
        json_schema_extra={"unit": "dB"},
    )
    hold_ms: int = Field(
        default=250,
        ge=0,
        le=20000,
        description="Keep the ducked level after speech ends.",
        json_schema_extra={"unit": "ms"},
    )
    release_ms: int = Field(
        default=600,
        gt=0,
        le=20000,
        description="Linear return from the ducked level to unity.",
        json_schema_extra={"unit": "ms"},
    )
