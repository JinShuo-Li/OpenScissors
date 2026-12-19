"""Typed parameters for transitions.foreground_occlusion."""

from typing import Literal

from pydantic import Field

from openscissors.colors import Opaque
from openscissors.timing import Record


class Params(Record):
    lead_frames: int = Field(
        default=4,
        ge=1,
        le=240,
        description="Frames the foreground takes to sweep from offscreen onto the covering hold.",
        json_schema_extra={"unit": "frames"},
    )
    hold_frames: int = Field(
        default=2,
        ge=1,
        le=120,
        description="Frames centered on the cut where the foreground stays centered and covers the frame.",
        json_schema_extra={"unit": "frames"},
    )
    tail_frames: int = Field(
        default=4,
        ge=1,
        le=240,
        description="Frames the foreground takes to sweep offscreen after the centered hold.",
        json_schema_extra={"unit": "frames"},
    )
    ease: Literal["linear", "smooth", "in", "out", "in-out"] = Field(
        default="in-out",
        description="Easing curve for the foreground sweep segments.",
    )
    color: Opaque = Field(
        default="#111111",
        description="Opaque panel color used when no foreground asset is supplied.",
    )
