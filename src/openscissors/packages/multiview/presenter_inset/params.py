"""Typed parameters for multiview.presenter_inset."""

import math
from typing import Self

from pydantic import Field, model_validator

from openscissors.colors import Color
from openscissors.component_support import parse_region
from openscissors.timing import Record


class Params(Record):
    box: tuple[float, float, float, float] = Field(
        default=(0.66, 0.64, 0.30, 0.30),
        description="Normalized inset box [x, y, width, height] on the canvas.",
    )
    focus: tuple[float, float] = Field(
        default=(0.5, 0.5),
        description="Normalized source point used as the center of the cover crop.",
    )
    corner_radius: float = Field(
        default=0.08,
        ge=0.0,
        le=0.5,
        description="Rounded corner radius as a fraction of the inset's shorter side.",
    )
    shadow: bool = Field(
        default=True,
        description="Attach a canvas-space drop shadow to the inset picture.",
    )
    shadow_color: Color = Field(
        default="#000000A0",
        description="Drop shadow color, including alpha.",
    )
    shadow_offset: tuple[float, float] = Field(
        default=(0.012, 0.018),
        description="Drop shadow offset normalized to canvas width and height.",
    )
    shadow_blur: float = Field(
        default=0.02,
        ge=0.0,
        le=0.5,
        description="Drop shadow Gaussian blur as a fraction of the canvas's shorter side.",
    )
    border_width: float = Field(
        default=0.008,
        ge=0.0,
        le=0.1,
        description="Border thickness as a fraction of the canvas's shorter side; zero disables the border clip.",
    )
    border_color: Color = Field(
        default="#FFFFFFE6",
        description="Border color, including alpha.",
    )

    @model_validator(mode="after")
    def check_geometry(self) -> Self:
        parse_region(self.box, "box")
        fx, fy = self.focus
        if not (math.isfinite(fx) and math.isfinite(fy)):
            raise ValueError("focus coordinates must be finite")
        if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
            raise ValueError("focus coordinates must lie inside normalized bounds")
        if any(abs(value) > 1.0 for value in self.shadow_offset):
            raise ValueError("shadow_offset is normalized to canvas width and height")
        return self
