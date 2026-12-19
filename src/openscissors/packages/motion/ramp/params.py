"""Typed parameters for motion.ramp."""

from typing import Literal, Self

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    mode: Literal["source_extent", "output_length"] = Field(
        default="source_extent",
        description="Preserve the selected clip's source interval (changing output length) or preserve output length (changing source extent).",
    )
    rates: tuple[float, ...] = Field(
        default=(),
        description="Optional speed factors at selected beat knots; empty applies slow_rate at each selected beat.",
    )
    slow_rate: float = Field(
        default=0.5,
        ge=0.05,
        le=16,
        description="Speed factor used at beat knots when rates is empty.",
    )
    edge_rate: float = Field(
        default=1.0,
        ge=0.05,
        le=16,
        description="Speed factor at the clip's start and end boundaries.",
    )
    max_knots: int = Field(
        default=4,
        ge=1,
        le=64,
        description="Maximum number of beat knots selected when rates is empty.",
    )
    beat_indices: tuple[int, ...] = Field(
        default=(),
        description="Optional zero-based indices into the sorted beat anchors inside the clip.",
    )
    target_frames: int | None = Field(
        default=None,
        ge=1,
        le=1000000,
        description="Optional output length for output_length mode; defaults to the current clip length.",
    )
    interpolation: Literal["nearest", "blend", "flow"] = Field(
        default="blend",
        description="Video sampling interpolation for retime segments.",
    )
    ripple: bool = Field(
        default=True,
        description="Shift following clips on the track when the output duration changes.",
    )

    @model_validator(mode="after")
    def check_rates(self) -> Self:
        for rate in self.rates:
            if not 0.05 <= rate <= 16:
                raise ValueError("Ramp rates must lie between 0.05 and 16")
        if len(set(self.beat_indices)) != len(self.beat_indices):
            raise ValueError("Beat indices must be unique")
        if tuple(sorted(self.beat_indices)) != self.beat_indices:
            raise ValueError("Beat indices must be increasing")
        return self
