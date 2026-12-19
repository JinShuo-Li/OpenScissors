"""Typed parameters for multiview.side_by_side."""

import math
from typing import Literal, Self

from pydantic import Field, model_validator

from openscissors.colors import Color
from openscissors.timing import Record


class Params(Record):
    layout: Literal["left-right", "top-bottom"] = Field(
        default="left-right",
        description="Arrange clip A and clip B left/right or top/bottom.",
    )
    gap: float = Field(
        default=0.02,
        ge=0.0,
        le=0.4,
        description="Normalized gap between the two panels, leaving the remaining space split evenly.",
    )
    margin: float = Field(
        default=0.0,
        ge=0.0,
        le=0.4,
        description="Normalized outer margin around both panels.",
    )
    focus_a: tuple[float, float] = Field(
        default=(0.5, 0.5),
        description="Normalized source focus point used as the center of clip A's cover crop.",
    )
    focus_b: tuple[float, float] = Field(
        default=(0.5, 0.5),
        description="Normalized source focus point used as the center of clip B's cover crop.",
    )
    corner_radius: float = Field(
        default=0.04,
        ge=0.0,
        le=0.5,
        description="Rounded corner radius as a fraction of each panel's shorter side.",
    )
    shadow: bool = Field(
        default=False,
        description="Attach a canvas-space drop shadow to both panels.",
    )
    shadow_color: Color = Field(
        default="#000000A0",
        description="Drop shadow color, including alpha.",
    )
    shadow_offset: tuple[float, float] = Field(
        default=(0.0, 0.008),
        description="Drop shadow offset normalized to canvas width and height.",
    )
    shadow_blur: float = Field(
        default=0.015,
        ge=0.0,
        le=0.5,
        description="Drop shadow Gaussian blur as a fraction of the canvas's shorter side.",
    )

    @model_validator(mode="after")
    def check_geometry(self) -> Self:
        if 2.0 * self.margin + self.gap >= 1.0 - 1e-9:
            raise ValueError(
                "gap and margin must leave positive space for both half-canvas panels"
            )
        for name, focus in (("focus_a", self.focus_a), ("focus_b", self.focus_b)):
            fx, fy = focus
            if not (math.isfinite(fx) and math.isfinite(fy)):
                raise ValueError(f"{name} coordinates must be finite")
            if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
                raise ValueError(f"{name} coordinates must lie inside normalized bounds")
        if any(abs(value) > 1.0 for value in self.shadow_offset):
            raise ValueError("shadow_offset is normalized to canvas width and height")
        return self
