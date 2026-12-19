"""Typed parameters for color.match."""

from pydantic import Field, model_validator

from openscissors.timing import Record


class Params(Record):
    match_exposure: bool = Field(
        default=True,
        description="Enable the exposure correction stage.",
    )
    match_balance: bool = Field(
        default=True,
        description="Enable the neutral-balance RGB gain correction stage.",
    )
    match_saturation: bool = Field(
        default=True,
        description="Enable the saturation correction stage.",
    )
    exposure_strength: float = Field(
        default=1.0,
        ge=0.0,
        le=2.0,
        description="Blend factor for the exposure correction (0 disables, 1 full match).",
    )
    balance_strength: float = Field(
        default=1.0,
        ge=0.0,
        le=2.0,
        description="Blend factor for the neutral-balance gain correction.",
    )
    saturation_strength: float = Field(
        default=1.0,
        ge=0.0,
        le=2.0,
        description="Blend factor for the saturation correction.",
    )
    sample_frames: int = Field(
        default=5,
        ge=1,
        le=31,
        description="Number of evenly spaced frames sampled from each temporal region.",
    )
    exclude_shadows: float = Field(
        default=0.02,
        ge=0.0,
        lt=1.0,
        description="Exclude pixels with encoded luma at or below this threshold.",
    )
    exclude_highlights: float = Field(
        default=0.98,
        gt=0.0,
        le=1.0,
        description="Exclude pixels with encoded luma at or above this threshold.",
    )
    exclude_clipped: bool = Field(
        default=True,
        description="Exclude pixels with any channel clipped to 0 or 255.",
    )
    max_exposure_stops: float = Field(
        default=4.0,
        gt=0.0,
        le=16.0,
        description="Symmetric clamp for estimated exposure correction in stops.",
    )
    min_gain: float = Field(
        default=0.125,
        gt=0.0,
        le=1.0,
        description="Lower clamp for each neutral-balance RGB gain.",
    )
    max_gain: float = Field(
        default=8.0,
        ge=1.0,
        le=32.0,
        description="Upper clamp for each neutral-balance RGB gain.",
    )
    max_saturation: float = Field(
        default=4.0,
        ge=0.0,
        le=8.0,
        description="Upper clamp for the emitted saturation multiplier.",
    )

    @model_validator(mode="after")
    def check_thresholds(self) -> "Params":
        if self.exclude_shadows >= self.exclude_highlights:
            raise ValueError("exclude_shadows must be below exclude_highlights")
        if self.min_gain > 1.0 or self.max_gain < 1.0:
            raise ValueError("min_gain must be <= 1 and max_gain must be >= 1")
        if not (self.match_exposure or self.match_balance or self.match_saturation):
            raise ValueError("Enable at least one color match stage")
        return self
