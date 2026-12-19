"""Typed parameters for multiview.four_up."""

import math
from typing import Self

from pydantic import Field, model_validator

from openscissors.colors import Color
from openscissors.timing import Record


class Params(Record):
    gap: float = Field(
        default=0.02,
        ge=0.0,
        le=0.4,
        description="Normalized central gap between columns and rows of the 2x2 grid.",
    )
    margin: float = Field(
        default=0.0,
        ge=0.0,
        le=0.4,
        description="Normalized outer margin around all four panels.",
    )
    focus: tuple[float, float] = Field(
        default=(0.5, 0.5),
        description="Normalized source focus point used as the center of each panel's cover crop.",
    )
    corner_radius: float = Field(
        default=0.03,
        ge=0.0,
        le=0.5,
        description="Rounded corner radius as a fraction of each panel's shorter side.",
    )
    shadow: bool = Field(
        default=False,
        description="Attach a canvas-space drop shadow to all four panels.",
    )
    shadow_color: Color = Field(
        default="#000000A0",
        description="Drop shadow color, including alpha.",
    )
    shadow_offset: tuple[float, float] = Field(
        default=(0.0, 0.006),
        description="Drop shadow offset normalized to canvas width and height.",
    )
    shadow_blur: float = Field(
        default=0.012,
        ge=0.0,
        le=0.5,
        description="Drop shadow Gaussian blur as a fraction of the canvas's shorter side.",
    )

    @model_validator(mode="after")
    def check_geometry(self) -> Self:
        if 2.0 * self.margin + self.gap >= 1.0 - 1e-9:
            raise ValueError(
                "gap and margin must leave positive space for all four grid panels"
            )
        fx, fy = self.focus
        if not (math.isfinite(fx) and math.isfinite(fy)):
            raise ValueError("focus coordinates must be finite")
        if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
            raise ValueError("focus coordinates must lie inside normalized bounds")
        if any(abs(value) > 1.0 for value in self.shadow_offset):
            raise ValueError("shadow_offset is normalized to canvas width and height")
        return self
