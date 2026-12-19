"""Typed parameters for color.backlit_face."""

import math

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    subject_box: tuple[float, float, float, float] = Field(
        default=(0.35, 0.2, 0.3, 0.4),
        description=(
            "Normalized [x, y, width, height] face/subject box used when no "
            "explicit input region is supplied."
        ),
    )
    target_gap_fraction: float = Field(
        default=0.65,
        gt=0.0,
        le=1.0,
        description=(
            "Fraction of the subject-to-background luma gap to close when "
            "computing the correction target."
        ),
    )
    correction_strength: float = Field(
        default=1.0,
        gt=0.0,
        le=2.0,
        description="Multiplier on the computed correction magnitude.",
    )
    gamma_weight: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description=(
            "Share of the correction assigned to midtone gamma; the remainder "
            "uses exposure."
        ),
    )
    max_exposure_stops: float = Field(
        default=2.0,
        gt=0.0,
        le=8.0,
        description="Upper clamp for the total correction expressed in exposure stops.",
    )
    min_backlight: float = Field(
        default=0.12,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum background-minus-subject encoded luma gap required to "
            "apply a correction."
        ),
    )
    feather: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description="Mask feather for the generated local subject grade mask.",
    )
    background_margin: float = Field(
        default=0.04,
        ge=0.0,
        le=0.5,
        description=(
            "Normalized margin around the subject box excluded when sampling "
            "background luma."
        ),
    )
    sample_frames: int = Field(
        default=5,
        ge=1,
        le=31,
        description="Number of evenly spaced frames sampled from the clip's temporal window.",
    )

    @model_validator(mode="after")
    def check_subject_box(self) -> "Params":
        x, y, w, h = self.subject_box
        if not all(math.isfinite(value) for value in (x, y, w, h)):
            raise ValueError("subject_box coordinates must be finite")
        if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0):
            raise ValueError("subject_box coordinates must lie inside normalized bounds")
        if x + w > 1.0 + 1e-9 or y + h > 1.0 + 1e-9:
            raise ValueError("subject_box must stay within the frame")
        return self
