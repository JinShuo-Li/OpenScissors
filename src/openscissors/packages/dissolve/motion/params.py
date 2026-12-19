"""Typed parameters for dissolve.motion."""

from typing import Literal

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    frames: int = Field(
        default=6,
        ge=1,
        le=240,
        description="Requested dissolve length in sequence frames, centered on the cut.",
        json_schema_extra={"unit": "frames"},
    )
    ease: Literal["linear", "smooth", "in", "out", "in-out"] = Field(
        default="linear",
        description="Easing curve across the dissolve window.",
    )
    blend: Literal["linear", "display"] = Field(
        default="linear",
        description="Blend in linear light (default) or display-encoded sRGB values.",
    )
    feather: float = Field(
        default=0,
        ge=0,
        le=0.5,
        description="Optional edge softness for non-dissolve transition kinds.",
    )
    allow_shorter: bool = Field(
        default=True,
        description="Apply the longest handle-feasible transition and report the shorter fallback.",
    )

    @model_validator(mode="before")
    @classmethod
    def _blend_alias(cls, data):
        if isinstance(data, dict) and data.get("blend") == "linear_light":
            return {**data, "blend": "linear"}
        return data
