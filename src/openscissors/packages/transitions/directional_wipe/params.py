"""Typed parameters for transitions.directional_wipe."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=10,
        ge=1,
        le=240,
        description="Requested wipe length in sequence frames, centered on each cut.",
        json_schema_extra={"unit": "frames"},
    )
    direction: Literal[
        "left-to-right", "right-to-left", "top-to-bottom", "bottom-to-top"
    ] = Field(
        default="left-to-right",
        description="Direction the incoming picture wipes across the outgoing picture.",
    )
    feather: float = Field(
        default=0.04,
        ge=0.0,
        le=0.5,
        description="Soft edge width as a fraction of the canvas's shorter side.",
    )
    ease: Literal["linear", "smooth", "in", "out", "in-out"] = Field(
        default="linear",
        description="Easing curve across the wipe window.",
    )
    blend: Literal["display", "linear"] = Field(
        default="display",
        description="Blend at the wipe edge in display-encoded sRGB or linear light.",
    )
    allow_shorter: bool = Field(
        default=True,
        description="Apply the longest handle-feasible wipe and report the shorter fallback.",
    )
