"""Typed parameters for color.halation."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    amount: float = Field(
        default=0.35,
        gt=0.0,
        le=1.0,
        description="Red-orange halation bloom strength.",
    )
    threshold: float = Field(
        default=0.72,
        ge=0.0,
        le=1.0,
        description="Encoded luma threshold above which highlights generate halation.",
    )
    radius: float = Field(
        default=0.05,
        gt=0.0,
        le=0.25,
        description="Halation glow radius as a fraction of the canvas's shorter side.",
    )
