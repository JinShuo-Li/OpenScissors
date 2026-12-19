"""Typed parameters for graphics.opening_title."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record

EaseName = Literal["linear", "smooth", "in", "out", "in-out"]


class Params(Record):
    title: str = Field(
        default="Opening Title",
        description="Primary title line; all three text fields empty falls back without edits.",
    )
    subtitle: str = Field(default="", description="Optional supporting subtitle line.")
    kicker: str = Field(default="", description="Optional small introductory line above the title.")
    start_frame: int = Field(
        default=0,
        ge=0,
        description="Timeline frame where the title clip begins when no selection range is given.",
    )
    duration_frames: int = Field(
        default=72,
        ge=2,
        le=100000,
        description="Title clip length in frames when no selection range is given.",
    )
    fade_frames: int = Field(
        default=12,
        ge=0,
        le=10000,
        description="Fade-in and fade-out duration in frames; zero disables opacity keys.",
    )
    scale_start: float = Field(
        default=0.96,
        ge=0.05,
        le=4.0,
        description="Picture scale at the first frame of the title animation.",
    )
    scale_end: float = Field(
        default=1.0,
        ge=0.05,
        le=4.0,
        description="Picture scale at the final frame of the title animation.",
    )
    ease: EaseName = Field(
        default="smooth",
        description="Easing curve applied to the scale move.",
    )
