"""Typed parameters for graphics.lower_third."""

from pydantic import Field

from openscissors.timing import Record


class Params(Record):
    name: str = Field(
        default="Name",
        description="Primary name line; empty name and role fall back without edits.",
    )
    role: str = Field(default="", description="Optional role or descriptor line below the name.")
    start_frame: int | None = Field(
        default=None,
        ge=0,
        description="Explicit timeline start frame; omit to anchor to the selected video clip.",
    )
    duration_frames: int = Field(
        default=72,
        ge=2,
        le=100000,
        description="Maximum lower-third duration in frames without a selection range.",
    )
    slide_frames: int = Field(
        default=10,
        ge=0,
        le=10000,
        description="Slide-in duration in frames from the left; zero disables slide keys.",
    )
    fade_frames: int = Field(
        default=8,
        ge=0,
        le=10000,
        description="Fade-in and fade-out duration in frames; zero disables opacity keys.",
    )
    slide_distance: float = Field(
        default=0.18,
        ge=0.0,
        le=1.0,
        description="Normalized canvas-width distance the panel starts left of its rest position.",
    )
