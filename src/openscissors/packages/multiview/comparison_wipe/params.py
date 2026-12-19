"""Typed parameters for multiview.comparison_wipe."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record

_SimpleEase = Literal["linear", "smooth", "in", "out", "in-out"]


class Params(Record):
    split: float = Field(
        default=0.5,
        ge=0.01,
        le=0.99,
        description="Normalized x split position: clip A is revealed left of it and clip B to the right.",
    )
    end_split: float | None = Field(
        default=None,
        ge=0.01,
        le=0.99,
        description="Optional final split position; when set mask_x and mask_w keys animate from split to end_split.",
    )
    ease: _SimpleEase = Field(
        default="linear",
        description="Easing for the first key of animated mask_x and mask_w channels.",
    )
    feather: float = Field(
        default=0.0,
        ge=0.0,
        le=0.5,
        description="Mask edge feather as a fraction of the mask's smaller dimension.",
    )
