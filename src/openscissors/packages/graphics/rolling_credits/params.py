"""Typed parameters for graphics.rolling_credits."""

from typing import Literal, Self

from pydantic import Field, model_validator

from openscissors.timing import Record

EaseName = Literal["linear", "smooth", "in", "out", "in-out"]


class Params(Record):
    lines: tuple[str, ...] = Field(
        default=("Director", "Camera"),
        description="Credit lines; empty strings create vertical spacing between credit groups.",
    )
    start_frame: int = Field(
        default=0,
        ge=0,
        description="Timeline frame where the credits clip begins without a selection range.",
    )
    duration_frames: int = Field(
        default=144,
        ge=2,
        le=100000,
        description="Credits clip length in frames without a selection range.",
    )
    start_y: float = Field(
        default=1.5,
        ge=-4.0,
        le=4.0,
        description="Picture y at the first frame; values above 1 start below the frame.",
    )
    end_y: float = Field(
        default=-0.5,
        ge=-4.0,
        le=4.0,
        description="Picture y at the final frame; values below 0 finish above the frame.",
    )
    ease: EaseName = Field(
        default="linear",
        description="Easing curve applied to the vertical roll.",
    )
    fade_frames: int = Field(
        default=0,
        ge=0,
        le=10000,
        description="Optional fade-in and fade-out duration in frames; zero disables opacity keys.",
    )
    font_size: float = Field(
        default=0.055,
        gt=0.0,
        le=0.5,
        description="Requested line size as a fraction of the canvas minimum dimension.",
    )
    leading: float = Field(
        default=1.25,
        ge=0.5,
        le=3.0,
        description="Line advance multiplier relative to the font size.",
    )
    weight: Literal["regular", "bold"] = Field(
        default="regular",
        description="Font weight for all credit lines.",
    )
    align: Literal["left", "center", "right"] = Field(
        default="center",
        description="Horizontal alignment of credit lines inside the card.",
    )

    @model_validator(mode="after")
    def check_roll(self) -> Self:
        if self.start_y <= self.end_y:
            raise ValueError("start_y must be greater than end_y so credits roll upward")
        return self
