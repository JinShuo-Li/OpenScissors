"""Typed parameters for color.grain."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    amount: float = Field(
        default=0.06,
        gt=0.0,
        le=0.5,
        description="Monochrome grain amplitude as a fraction of full scale.",
    )
    seed: int = Field(
        default=11,
        ge=0,
        le=2147483647,
        description="Base deterministic grain seed; the first target uses it verbatim.",
    )
