"""Typed parameters for audio.mastering. Units are part of the schema."""

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    target_lufs: float | None = Field(
        default=-14.0,
        ge=-70.0,
        le=-5.0,
        description="Integrated loudness target in LUFS for the sequence master; null disables loudness normalization.",
        json_schema_extra={"unit": "LUFS"},
    )
    gain_db: float = Field(
        default=0.0,
        ge=-24.0,
        le=24.0,
        description="Static master gain trim in decibels added to the existing master gain.",
        json_schema_extra={"unit": "dB"},
    )
    compress: bool = Field(
        default=True,
        description="Enable the master bus compressor.",
    )
    limit: bool = Field(
        default=True,
        description="Enable the master brick-wall limiter.",
    )
    eq_low_db: float = Field(
        default=0.0,
        ge=-12.0,
        le=12.0,
        description="Master low-shelf (120 Hz) trim in decibels.",
        json_schema_extra={"unit": "dB"},
    )
    eq_presence_db: float = Field(
        default=0.0,
        ge=-12.0,
        le=12.0,
        description="Master presence (2.5 kHz) trim in decibels.",
        json_schema_extra={"unit": "dB"},
    )
    eq_high_db: float = Field(
        default=0.0,
        ge=-12.0,
        le=12.0,
        description="Master high-shelf (8 kHz) trim in decibels.",
        json_schema_extra={"unit": "dB"},
    )

    @model_validator(mode="after")
    def check_loudness(self) -> "Params":
        if self.target_lufs is not None and not -70.0 <= self.target_lufs <= -5.0:
            raise ValueError("target_lufs must lie between -70 and -5 LUFS")
        return self
