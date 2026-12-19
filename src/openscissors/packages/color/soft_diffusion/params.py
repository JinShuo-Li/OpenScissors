"""Typed parameters for color.soft_diffusion."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    amount: float = Field(
        default=0.35,
        gt=0.0,
        le=1.0,
        description="Blend toward the blurred copy; zero is sharp, one is fully diffused.",
    )
    radius: float = Field(
        default=0.035,
        gt=0.0,
        le=0.25,
        description="Diffusion blur radius as a fraction of the canvas's shorter side.",
    )
