"""Timeline spans use frames. Source offsets use exact seconds."""

from fractions import Fraction
from typing import Annotated, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

Frame = Annotated[int, Field(strict=True, ge=0)]
Count = Annotated[int, Field(strict=True, gt=0)]


def _exact(value: object) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (str, int, Fraction)):
        raise ValueError("Use an integer or rational string such as '30000/1001'")
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("Invalid rational number") from exc


Rational = Annotated[Fraction, BeforeValidator(_exact)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FrameRange(Record):
    """A nonempty half-open interval [start, end)."""

    start: Frame
    end: Count

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.start >= self.end:
            raise ValueError("A range must have positive length")
        return self

    @property
    def length(self) -> int:
        return self.end - self.start

    def intersect(self, other: "FrameRange") -> "FrameRange | None":
        start, end = max(self.start, other.start), min(self.end, other.end)
        return FrameRange(start=start, end=end) if start < end else None


class Clock(Record):
    fps: Rational = Field(default=Fraction(30), gt=0)
    sample_rate: Count = 48000

    def sample_at(self, frame: int) -> int:
        """Round absolute boundaries to avoid accumulating sample drift."""
        return round(frame * self.sample_rate / self.fps)
