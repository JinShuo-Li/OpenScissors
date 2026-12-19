"""Typed parameters for transitions.whip_pan."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=8,
        ge=1,
        le=240,
        description="Requested push transition length in sequence frames, centered on each cut.",
        json_schema_extra={"unit": "frames"},
    )
    direction: Literal[
        "left-to-right", "right-to-left", "top-to-bottom", "bottom-to-top"
    ] = Field(
        default="left-to-right",
        description="Direction the pushed picture travels across the frame.",
    )
    motion_blur: float = Field(
        default=0.55,
        ge=0.0,
        le=1.0,
        description="Peak directional blur strength during the push.",
    )
    feather: float = Field(
        default=0.0,
        ge=0.0,
        le=0.5,
        description="Optional edge softness as a fraction of the canvas's shorter side.",
    )
    ease: Literal["linear", "smooth", "in", "out", "in-out"] = Field(
        default="in-out",
        description="Easing curve across the push window.",
    )
    blend: Literal["display", "linear"] = Field(
        default="display",
        description="Blend during the push in display-encoded sRGB or linear light.",
    )
    allow_shorter: bool = Field(
        default=True,
        description="Apply the longest handle-feasible push and report the shorter fallback.",
    )
