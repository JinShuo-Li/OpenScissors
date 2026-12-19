"""Typed parameters for rhythm.still_push_pull."""

from typing import Literal

from pydantic import Field

from openscissors.timing import Record

_SimpleEase = Literal["linear", "smooth", "in", "out", "in-out"]


class Params(Record):
    start_scale: float = Field(
        default=1.0,
        gt=0.0,
        le=8.0,
        description="Picture scale at the first clip frame.",
    )
    end_scale: float = Field(
        default=1.12,
        gt=0.0,
        le=8.0,
        description="Picture scale at the final clip frame.",
    )
    start_x: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Normalized source focus x at the first frame.",
    )
    start_y: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Normalized source focus y at the first frame.",
    )
    end_x: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Normalized source focus x at the final frame.",
    )
    end_y: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Normalized source focus y at the final frame.",
    )
    ease: _SimpleEase = Field(
        default="smooth",
        description="Easing between the first and final transform keys.",
    )
    ensure_fill: bool = Field(
        default=True,
        description="Raise endpoint scales when needed to keep the image covering the canvas.",
    )
