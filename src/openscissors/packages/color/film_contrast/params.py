"""Typed parameters for color.film_contrast."""

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    strength: float = Field(
        default=0.65,
        ge=0.0,
        le=1.0,
        description="S-curve contrast strength around mid-grey.",
    )
    toe_lift: float = Field(
        default=0.02,
        ge=0.0,
        le=0.2,
        description="Black-point toe lift that gives film a soft matte floor.",
    )
    shoulder_rolloff: float = Field(
        default=0.04,
        ge=0.0,
        le=0.2,
        description="Highlight shoulder rolloff lowering the white endpoint.",
    )
    saturation: float = Field(
        default=1.0,
        ge=0.0,
        le=2.0,
        description=(
            "Multiplier applied to the clip's original grade saturation; "
            "1 leaves it untouched."
        ),
    )

    @model_validator(mode="after")
    def check_curve_monotonic(self) -> "Params":
        black = self.toe_lift
        white = 1.0 - self.shoulder_rolloff
        low = black + (0.25 - black) * (1.0 - 0.6 * self.strength)
        high = 0.75 + (white - 0.75) * (0.6 * self.strength)
        values = (black, low, 0.5, high, white)
        if any(right <= left for left, right in zip(values, values[1:], strict=False)):
            raise ValueError(
                "Filmic curve anchors must be strictly increasing; reduce toe_lift, "
                "shoulder_rolloff or strength"
            )
        return self
