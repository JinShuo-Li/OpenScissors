"""Typed parameters for multiview.data_overlay."""

from string import Formatter
from typing import Literal, Self

from pydantic import Field, model_validator

from openscissors.colors import Color
from openscissors.component_support import parse_region
from openscissors.timing import Record

TEMPLATE_FIELDS = ("label", "value", "unit", "prefix", "suffix")


class Params(Record):
    template: str = Field(
        default="",
        description=(
            "Optional format template using {label}, {value}, {unit}, {prefix} and {suffix}; "
            "empty concatenates prefix, label, value, unit and suffix."
        ),
    )
    prefix: str = Field(default="", description="Text placed before the readout value.")
    suffix: str = Field(default="", description="Text placed after the readout unit.")
    unit: str = Field(default="", description="Unit text placed after the formatted value.")
    label: str = Field(default="", description="Label text supplied to templates or prefixing.")
    decimals: int = Field(
        default=0,
        ge=0,
        le=6,
        description="Number of decimal places used to format numeric values.",
    )
    box: tuple[float, float, float, float] = Field(
        default=(0.58, 0.06, 0.38, 0.22),
        description="Normalized card box [x, y, width, height] on the canvas.",
    )
    font_size: float = Field(
        default=0.09,
        gt=0.0,
        le=1.0,
        description="Readout font size as a fraction of the canvas's shorter side.",
    )
    text_color: Color = Field(
        default="#FFFFFF",
        description="Readout text color.",
    )
    fill: Color = Field(
        default="#0B1220D9",
        description="Card panel fill color, including alpha.",
    )
    border: Color = Field(
        default="#FFFFFF33",
        description="Card border color, including alpha.",
    )
    border_width: float = Field(
        default=0.0,
        ge=0.0,
        le=0.25,
        description="Card border thickness as a fraction of the canvas's shorter side.",
    )
    radius: float = Field(
        default=0.04,
        ge=0.0,
        le=0.5,
        description="Card corner radius as a fraction of the canvas's shorter side.",
    )
    padding: float = Field(
        default=0.05,
        ge=0.0,
        le=0.5,
        description="Card inner padding and text wrap margin as a fraction of the canvas's shorter side.",
    )
    weight: Literal["regular", "bold"] = Field(
        default="bold",
        description="Readout font weight.",
    )
    align: Literal["left", "center", "right"] = Field(
        default="left",
        description="Horizontal readout text alignment.",
    )
    leading: float = Field(
        default=1.2,
        ge=0.5,
        le=3.0,
        description="Line height multiplier for wrapped readout text.",
    )
    hold_frames: int = Field(
        default=0,
        ge=0,
        le=1000000,
        description="Extra frames after the last series entry; zero holds the last readout until the timeline end.",
    )

    @model_validator(mode="after")
    def check_params(self) -> Self:
        parse_region(self.box, "box")
        if self.template:
            try:
                parsed = list(Formatter().parse(self.template))
            except ValueError as exc:
                raise ValueError(f"template is invalid: {exc}") from None
            for _literal, field_name, _spec, _conversion in parsed:
                if field_name is None:
                    continue
                if field_name not in TEMPLATE_FIELDS:
                    raise ValueError(
                        f"template references unknown field {{{field_name}}}; supported fields "
                        "are label, value, unit, prefix and suffix"
                    )
        return self
