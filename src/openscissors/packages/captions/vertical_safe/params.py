"""Typed parameters for captions.vertical_safe."""

import re

from pydantic import Field, model_validator

from openscissors.timing import Record

_STYLE_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")


class Params(Record):
    style_names: tuple[str, ...] = Field(
        default=(),
        description="Specific caption styles to update; empty selects every style on the sequence.",
    )
    side_fraction: float = Field(
        default=0.06,
        ge=0.0,
        le=0.45,
        description="Horizontal safe inset per side as a fraction of sequence width.",
    )
    vertical_fraction: float = Field(
        default=0.08,
        ge=0.0,
        le=0.45,
        description="Vertical safe inset per edge as a fraction of sequence height.",
    )
    vertical_boost: float = Field(
        default=0.04,
        ge=0.0,
        le=0.30,
        description="Extra vertical inset fraction added for portrait/vertical sequences.",
    )
    scale: float = Field(
        default=1.0,
        gt=0.1,
        le=4.0,
        description="Multiplier applied once to target style font sizes; 1.0 leaves sizes unchanged.",
    )

    @model_validator(mode="after")
    def check_params(self) -> "Params":
        if len(set(self.style_names)) != len(self.style_names):
            raise ValueError("style_names must not contain duplicates")
        for name in self.style_names:
            if not _STYLE_NAME.fullmatch(name):
                raise ValueError(
                    f"Invalid caption style name {name!r}; use letters, digits, underscore or hyphen"
                )
        if self.vertical_fraction + self.vertical_boost > 0.45:
            raise ValueError(
                "vertical_fraction plus vertical_boost must not exceed 0.45"
            )
        return self
