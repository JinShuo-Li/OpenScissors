"""Typed parameters for rhythm.stabilize_crop."""

from typing import Literal

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    region: tuple[float, float, float, float] = Field(
        default=(0.3, 0.3, 0.4, 0.4),
        description="Normalized background region tracked for automatic motion estimation.",
    )
    strength: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Fraction of inverse trajectory motion applied as stabilization.",
    )
    zoom: float = Field(
        default=1.0,
        ge=1.0,
        le=4.0,
        description="Minimum picture scale added over automatic border covering.",
    )
    smoothing_frames: int = Field(
        default=6,
        ge=0,
        le=120,
        description="Temporal smoothing radius applied to trajectory points.",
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
