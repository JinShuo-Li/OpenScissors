"""Typed parameters for graphics.tracked_label."""

from typing import Literal, Self

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    label: str = Field(
        default="Subject",
        description="Primary label text; empty label and sublabel fall back without edits.",
    )
    sublabel: str = Field(default="", description="Optional secondary label line.")
    region: tuple[float, float, float, float] = Field(
        default=(0.35, 0.2, 0.3, 0.4),
        description="Initial normalized subject box x,y,width,height for automatic tracking.",
    )
    offset_x: float = Field(
        default=0.0,
        ge=-1.0,
        le=1.0,
        description="Normalized canvas x offset applied to the tracked subject center.",
    )
    offset_y: float = Field(
        default=0.0,
        ge=-1.0,
        le=1.0,
        description="Normalized canvas y offset applied to the tracked subject center.",
    )
    sampling_step: int = Field(
        default=3,
        ge=1,
        le=60,
        description="Automatic tracking sample interval in frames.",
    )
    weighting: Literal["uniform", "center", "histogram"] = Field(
        default="center",
        description="Optical-flow feature weighting for automatic tracking.",
    )
    smoothing_frames: int = Field(
        default=0,
        ge=0,
        le=60,
        description="Optional temporal smoothing radius in frames.",
    )

    @model_validator(mode="after")
    def check_region(self) -> Self:
        x, y, width, height = self.region
        if not (
            0.0 <= x < 1.0
            and 0.0 <= y < 1.0
            and 0.0 < width <= 1.0
            and 0.0 < height <= 1.0
            and x + width <= 1.0 + 1e-9
            and y + height <= 1.0 + 1e-9
        ):
            raise ValueError("region must be a normalized box inside the frame")
        return self
