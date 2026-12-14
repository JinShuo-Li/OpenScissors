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
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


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

    def _drop(self) -> int:
        if self.fps not in (Fraction(30000, 1001), Fraction(60000, 1001)):
            raise ValueError("Drop-frame requires 30000/1001 or 60000/1001 fps")
        return round(self.fps) // 15

    def timecode(self, frame: int, *, drop: bool = False) -> str:
        """SMPTE labels. Hours do not wrap at midnight."""
        if frame < 0:
            raise ValueError("Negative frame")
        rate = max(1, round(self.fps))
        if drop:
            skip = self._drop()
            tens, tail = divmod(frame, rate * 600 - 9 * skip)
            frame += skip * (9 * tens + max(0, tail - skip) // (rate * 60 - skip))
        seconds, f = divmod(frame, rate)
        minutes, s = divmod(seconds, 60)
        h, m = divmod(minutes, 60)
        separator = ";" if drop else ":"
        return f"{h:02}:{m:02}:{s:02}{separator}{f:02}"

    def frame_at(self, label: str) -> int:
        """Accept 12f, 2.5s, rational seconds or a non-wrapping SMPTE label."""
        import re

        if re.fullmatch(r"\d+f", label):
            return int(label[:-1])
        if label.endswith("s"):
            seconds = _exact(label[:-1])
            if seconds >= 0:
                return round(seconds * self.fps)
        match = re.fullmatch(r"(\d+):(\d\d):(\d\d)[:;](\d{2,})", label)
        if not match:
            raise ValueError(f"Invalid time: {label}")
        h, m, s, f = map(int, match.groups())
        nominal = max(1, round(self.fps))
        if m >= 60 or s >= 60 or f >= nominal:
            raise ValueError(f"Invalid timecode: {label}")
        minutes = h * 60 + m
        result = (minutes * 60 + s) * nominal + f
        if ";" in label:
            skip = self._drop()
            if m % 10 and s == 0 and f < skip:
                raise ValueError("Nonexistent drop-frame label")
            result -= skip * (minutes - minutes // 10)
        return result
