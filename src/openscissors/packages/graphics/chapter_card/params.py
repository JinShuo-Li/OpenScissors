"""Typed parameters for graphics.chapter_card."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record

EaseName = Literal["linear", "smooth", "in", "out", "in-out"]


class Params(Record):
    number: str = Field(default="", description="Optional chapter number shown above the title.")
    title: str = Field(
        default="Chapter",
        description="Primary chapter title; all three text fields empty falls back without edits.",
    )
    subtitle: str = Field(default="", description="Optional subtitle line below the chapter title.")
    start_frame: int = Field(
        default=0,
        ge=0,
        description="Timeline frame where the chapter card begins without a selection range.",
    )
    duration_frames: int = Field(
        default=72,
        ge=2,
        le=100000,
        description="Chapter card length in frames without a selection range.",
    )
    fade_frames: int = Field(
        default=12,
        ge=0,
        le=10000,
        description="Fade-in and fade-out duration in frames; zero disables opacity keys.",
    )
    scale_start: float = Field(
        default=0.97,
        ge=0.05,
        le=4.0,
        description="Picture scale at the first frame of the chapter animation.",
    )
    scale_end: float = Field(
        default=1.0,
        ge=0.05,
        le=4.0,
        description="Picture scale at the final frame of the chapter animation.",
    )
    ease: EaseName = Field(
        default="smooth",
        description="Easing curve applied to the scale move.",
    )
