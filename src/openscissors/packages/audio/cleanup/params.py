"""Typed parameters for audio.cleanup. Units are part of the schema."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    highpass_hz: int = Field(
        default=80,
        ge=0,
        le=20000,
        description="Minimum high-pass cutoff in hertz; an already higher track cutoff is kept.",
        json_schema_extra={"unit": "Hz"},
    )
    denoise: bool = Field(
        default=True,
        description="Enable spectral denoise on the target track mix.",
    )
    low_eq_db: float = Field(
        default=0.0,
        ge=-12.0,
        le=12.0,
        description="Gentle low-shelf (120 Hz) adjustment in decibels.",
        json_schema_extra={"unit": "dB"},
    )
    presence_eq_db: float = Field(
        default=0.0,
        ge=-12.0,
        le=12.0,
        description="Presence (2.5 kHz) adjustment in decibels.",
        json_schema_extra={"unit": "dB"},
    )
    high_eq_db: float = Field(
        default=0.0,
        ge=-12.0,
        le=12.0,
        description="High-shelf (8 kHz) adjustment in decibels.",
        json_schema_extra={"unit": "dB"},
    )
