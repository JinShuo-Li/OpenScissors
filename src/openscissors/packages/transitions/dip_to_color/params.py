"""Typed parameters for transitions.dip_to_color."""

from typing import Literal

from pydantic import Field

from openscissors.colors import Opaque
from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=12,
        ge=1,
        le=240,
        description="Requested dip length in sequence frames, centered on each cut.",
        json_schema_extra={"unit": "frames"},
    )
    color: Opaque = Field(
        default="#000000",
        description="Opaque color the picture dips through at the cut midpoint.",
    )
    ease: Literal["linear", "smooth", "in", "out", "in-out"] = Field(
        default="linear",
        description="Easing curve across the dip window.",
    )
    blend: Literal["linear", "display"] = Field(
        default="linear",
        description="Blend toward the dip color in linear light or display-encoded sRGB.",
    )
    allow_shorter: bool = Field(
        default=True,
        description="Apply the longest handle-feasible dip and report the shorter fallback.",
    )
