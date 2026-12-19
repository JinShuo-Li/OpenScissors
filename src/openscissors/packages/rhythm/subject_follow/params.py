"""Typed parameters for rhythm.subject_follow."""

from typing import Literal

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    region: tuple[float, float, float, float] = Field(
        default=(0.35, 0.2, 0.3, 0.4),
        description="Initial normalized subject box x,y,width,height for automatic tracking.",
    )
    anchor_x: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Normalized canvas x where the subject center should sit.",
    )
    anchor_y: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Normalized canvas y where the subject center should sit.",
    )
    zoom: float = Field(
        default=1.0,
        ge=1.0,
        le=4.0,
        description="Minimum picture scale; automatic fill-cover may raise it further.",
    )
    fill_frame: bool = Field(
        default=True,
        description="Raise the scale when needed so reframing never exposes canvas borders.",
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
    def check_region(self):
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
