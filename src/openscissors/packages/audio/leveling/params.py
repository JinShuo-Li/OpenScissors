"""Typed parameters for audio.leveling. Units are part of the schema."""

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    target_db: float = Field(
        default=-18.0,
        ge=-60.0,
        le=0.0,
        description="Target RMS level in dBFS for active windows.",
        json_schema_extra={"unit": "dBFS"},
    )
    window_ms: int = Field(
        default=400,
        ge=40,
        le=10000,
        description="Analysis window length for decoded clip RMS measurement.",
        json_schema_extra={"unit": "ms"},
    )
    hop_ms: int = Field(
        default=100,
        ge=10,
        le=10000,
        description="Step between consecutive decoded analysis windows.",
        json_schema_extra={"unit": "ms"},
    )
    min_gain_db: float = Field(
        default=-12.0,
        ge=-48.0,
        le=0.0,
        description="Lowest allowed generated gain in decibels.",
        json_schema_extra={"unit": "dB"},
    )
    max_gain_db: float = Field(
        default=12.0,
        ge=0.0,
        le=36.0,
        description="Highest allowed generated gain in decibels.",
        json_schema_extra={"unit": "dB"},
    )
    gate_db: float = Field(
        default=-50.0,
        ge=-120.0,
        le=0.0,
        description="Windows at or below this RMS level are left at unity gain instead of boosting silence.",
        json_schema_extra={"unit": "dBFS"},
    )

    @model_validator(mode="after")
    def check_gain_bounds(self) -> "Params":
        if self.min_gain_db > self.max_gain_db:
            raise ValueError("min_gain_db must not exceed max_gain_db")
        return self
