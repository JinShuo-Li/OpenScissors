"""Typed parameters for graphics.data_counter."""

import math
from typing import Literal, Self

from pydantic import Field, model_validator

from openscissors.timing import Record

EaseName = Literal["linear", "smooth", "in", "out", "in-out"]


class Params(Record):
    start_value: float = Field(
        default=0.0,
        description="Numeric value displayed by the first interpolated step.",
    )
    end_value: float = Field(
        default=100.0,
        description="Numeric value reached by the final interpolated step.",
    )
    steps: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Number of sequential step cards and generated card assets.",
    )
    prefix: str = Field(default="", description="Text inserted before each formatted number.")
    suffix: str = Field(default="", description="Text inserted after each formatted number.")
    label: str = Field(default="", description="Optional caption line below the counter value.")
    decimals: int = Field(
        default=0,
        ge=0,
        le=6,
        description="Number of fractional digits shown after the decimal point.",
    )
    grouping: bool = Field(
        default=True,
        description="Insert thousands separators into formatted numbers.",
    )
    start_frame: int = Field(
        default=0,
        ge=0,
        description="Timeline frame where the counter sequence begins without a selection range.",
    )
    duration_frames: int = Field(
        default=72,
        ge=2,
        le=100000,
        description="Total sequence duration in frames without a selection range.",
    )
    ease: EaseName = Field(
        default="smooth",
        description="Easing curve applied to the numeric interpolation across steps.",
    )

    @model_validator(mode="after")
    def check_values(self) -> Self:
        if not math.isfinite(self.start_value) or not math.isfinite(self.end_value):
            raise ValueError("start_value and end_value must be finite numbers")
        return self
