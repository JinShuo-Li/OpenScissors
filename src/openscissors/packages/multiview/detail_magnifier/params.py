"""Typed parameters for multiview.detail_magnifier."""

from typing import Self

from pydantic import Field, model_validator

from openscissors.colors import Color
from openscissors.component_support import parse_region
from openscissors.timing import Record


class Params(Record):
    region: tuple[float, float, float, float] = Field(
        default=(0.25, 0.25, 0.5, 0.5),
        description="Normalized source region [x, y, width, height] shown in the magnifier.",
    )
    box: tuple[float, float, float, float] = Field(
        default=(0.66, 0.58, 0.3, 0.3),
        description="Normalized inset box [x, y, width, height] on the canvas.",
    )
    aspect_tolerance: float = Field(
        default=0.02,
        ge=0.0,
        le=0.5,
        description="Allowed relative mismatch between the region pixel aspect and inset box aspect before failing.",
    )
    corner_radius: float = Field(
        default=0.06,
        ge=0.0,
        le=0.5,
        description="Rounded corner radius as a fraction of the inset's shorter side.",
    )
    shadow: bool = Field(
        default=True,
        description="Attach a canvas-space drop shadow to the magnified inset.",
    )
    shadow_color: Color = Field(
        default="#000000A0",
        description="Drop shadow color, including alpha.",
    )
    shadow_offset: tuple[float, float] = Field(
        default=(0.012, 0.016),
        description="Drop shadow offset normalized to canvas width and height.",
    )
    shadow_blur: float = Field(
        default=0.02,
        ge=0.0,
        le=0.5,
        description="Drop shadow Gaussian blur as a fraction of the canvas's shorter side.",
    )

    @model_validator(mode="after")
    def check_geometry(self) -> Self:
        parse_region(self.region, "region")
        parse_region(self.box, "box")
        if any(abs(value) > 1.0 for value in self.shadow_offset):
            raise ValueError("shadow_offset is normalized to canvas width and height")
        return self
