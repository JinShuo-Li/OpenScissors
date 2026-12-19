"""Typed parameters for transitions.luma_reveal."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=12,
        ge=1,
        le=240,
        description="Requested luma reveal length in sequence frames, centered on each cut.",
        json_schema_extra={"unit": "frames"},
    )
    ease: Literal["linear", "smooth", "in", "out", "in-out"] = Field(
        default="linear",
        description="Easing curve across the reveal window.",
    )
    blend: Literal["display", "linear"] = Field(
        default="display",
        description="Blend in display-encoded sRGB or linear light.",
    )
    allow_shorter: bool = Field(
        default=True,
        description="Apply the longest handle-feasible reveal and report the shorter fallback.",
    )
