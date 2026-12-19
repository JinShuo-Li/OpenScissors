"""One musical clock: rational quarter notes, meter bars, tempo integration.

Musical positions are exact rational quarter notes.  Bars are derived from a
:class:`MeterMap`; seconds come from integrating a :class:`TempoMap`.  Picture
frames and audio samples are only produced at output boundaries with explicit
nearest-integer (Python half-even) rounding, always from the absolute boundary
rather than accumulated increments.

Tempo-ramp domain
-----------------
Constant tempo sections are integrated exactly.  A declared usable ramp
interpolates *seconds per quarter note* linearly in musical position over
``[at, end_at]``, which keeps the cumulative time exact rational::

    time(dx) = spq0 * dx + (spq1 - spq0) * dx^2 / (2 * L)

A ramp is owned by the event at ``at``.  No other tempo event may start inside
its interval; ``end_bpm`` continues constantly after ``end_at`` until the next
event.  Inverting a ramp for an arbitrary sample seek uses high-precision
Decimal arithmetic and converts the interior position to a bounded rational
(denominator at most 10**12), documented here and in ``SCORING.md``.  Constant
sections and ramp endpoints invert exactly.
"""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Literal, Self

from pydantic import Field, model_validator

from ..timing import Clock, Rational, Record

_INTERIOR_DENOMINATOR = 10**12


def _exact(value: object, label: str = "value") -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (str, int, Fraction)):
        raise ValueError(f"{label} must be an integer or rational string")
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"Invalid rational {label}") from exc


class MeterChange(Record):
    """Meter starting at a bar boundary in quarter notes."""

    at: Rational = Field(default=Fraction(0), ge=0)
    numerator: int = Field(default=4, ge=1, le=64)
    denominator: int = Field(default=4, ge=1, le=64)

    @model_validator(mode="after")
    def check_denominator(self) -> Self:
        if self.denominator & (self.denominator - 1):
            raise ValueError("Meter denominator must be a power of two")
        return self

    @property
    def bar_quarters(self) -> Fraction:
        return Fraction(self.numerator * 4, self.denominator)


class BarSpan(Record):
    """A notated bar.  Bar 0 is the pickup bar when one exists."""

    number: int = Field(ge=0)
    start: Rational = Field(ge=0)
    end: Rational = Field(gt=0)
    length: Rational = Field(gt=0)
    numerator: int = Field(ge=1)
    denominator: int = Field(ge=1)
    pickup: bool = False


class MeterMap(Record):
    """Meter changes plus an optional pickup (anacrusis) before bar 1.

    Position zero is the start of the pickup when ``pickup > 0``, otherwise the
    downbeat of bar 1.  The pickup bar is numbered 0 and bar 1 starts at
    ``pickup`` quarter notes.
    """

    changes: tuple[MeterChange, ...] = (MeterChange(),)
    pickup: Rational = Field(default=Fraction(0), ge=0)

    @model_validator(mode="after")
    def check_changes(self) -> Self:
        if not self.changes:
            raise ValueError("MeterMap requires at least one meter change")
        if self.changes[0].at != 0:
            raise ValueError("The first meter change must start at position 0")
        for left, right in zip(self.changes, self.changes[1:], strict=False):
            if right.at <= left.at:
                raise ValueError("Meter changes must have strictly increasing positions")
        if self.pickup >= self.changes[0].bar_quarters:
            raise ValueError("Pickup must be shorter than a full bar")
        cursor = Fraction(self.pickup)
        active = 0
        while active + 1 < len(self.changes) and self.changes[active + 1].at <= cursor:
            if self.changes[active + 1].at < cursor:
                raise ValueError("Meter change falls inside the pickup bar")
            active += 1
        for index in range(active + 1, len(self.changes)):
            nxt = self.changes[index]
            bar = self.changes[active].bar_quarters
            distance = nxt.at - cursor
            if distance <= 0 or distance % bar:
                raise ValueError(
                    f"Meter change at {nxt.at} does not align with a bar boundary"
                )
            cursor = nxt.at
            active = index
        return self

    def _active_change(self, position: Fraction) -> MeterChange:
        if position < 0:
            raise ValueError("Position cannot be negative")
        active = self.changes[0]
        for change in self.changes[1:]:
            if change.at <= position:
                active = change
            else:
                break
        return active

    def _active_index(self, position: Fraction) -> int:
        idx = 0
        for index, change in enumerate(self.changes):
            if change.at <= position:
                idx = index
            else:
                break
        return idx

    def bar_length(self, bar: int) -> Fraction:
        if bar < 0:
            raise ValueError("Bar numbers cannot be negative")
        if bar == 0:
            if self.pickup <= 0:
                raise ValueError("Score has no pickup bar")
            return Fraction(self.pickup)
        start = self.bar_start(bar)
        return self._active_change(start).bar_quarters

    def bar_start(self, bar: int) -> Fraction:
        if bar < 0:
            raise ValueError("Bar numbers cannot be negative")
        if bar == 0:
            if self.pickup <= 0:
                raise ValueError("Score has no pickup bar")
            return Fraction(0)
        cursor = Fraction(self.pickup)
        remaining = bar - 1
        index = self._active_index(cursor)
        while True:
            active = self.changes[index]
            bar_len = active.bar_quarters
            next_at = self.changes[index + 1].at if index + 1 < len(self.changes) else None
            if next_at is None:
                return cursor + remaining * bar_len
            if cursor == next_at:
                index += 1
                continue
            count = (next_at - cursor) / bar_len
            if count.denominator != 1:
                raise ValueError("Meter change does not align with a bar boundary")
            bars_here = int(count)
            if remaining < bars_here:
                return cursor + remaining * bar_len
            remaining -= bars_here
            cursor = next_at
            index += 1

    def bar_span(self, bar: int) -> tuple[Fraction, Fraction]:
        start = self.bar_start(bar)
        return start, start + self.bar_length(bar)

    def bar_for_position(self, position: Fraction) -> int:
        if position < 0:
            raise ValueError("Position cannot be negative")
        if self.pickup > 0 and position < self.pickup:
            return 0
        cursor = Fraction(self.pickup)
        number = 1
        index = self._active_index(cursor)
        while True:
            active = self.changes[index]
            bar_len = active.bar_quarters
            next_at = self.changes[index + 1].at if index + 1 < len(self.changes) else None
            if next_at is None or position < next_at:
                offset = (position - cursor) // bar_len
                return number + int(offset)
            count = (next_at - cursor) / bar_len
            if count.denominator != 1:
                raise ValueError("Meter change does not align with a bar boundary")
            number += int(count)
            cursor = next_at
            index += 1

    def bars_until(self, end_position: Fraction) -> list[BarSpan]:
        """Return every bar whose start is before ``end_position``."""
        if end_position <= 0:
            return []
        bars: list[BarSpan] = []
        if self.pickup > 0:
            first = self.changes[0]
            bars.append(
                BarSpan(
                    number=0,
                    start=Fraction(0),
                    end=Fraction(self.pickup),
                    length=Fraction(self.pickup),
                    numerator=first.numerator,
                    denominator=first.denominator,
                    pickup=True,
                )
            )
        cursor = Fraction(self.pickup)
        number = 1
        index = self._active_index(cursor)
        while cursor < end_position:
            active = self.changes[index]
            next_at = self.changes[index + 1].at if index + 1 < len(self.changes) else None
            if next_at is not None and cursor == next_at:
                index += 1
                active = self.changes[index]
            bar_len = active.bar_quarters
            bars.append(
                BarSpan(
                    number=number,
                    start=cursor,
                    end=cursor + bar_len,
                    length=bar_len,
                    numerator=active.numerator,
                    denominator=active.denominator,
                    pickup=False,
                )
            )
            cursor += bar_len
            number += 1
        return bars

    def bar_count(self, length: Fraction) -> int:
        """Count bars touched by ``[0, length)``, including a pickup bar."""
        if length <= 0:
            return 0
        bars = self.bars_until(length)
        return len(bars)

    def bar_range(
        self, start_bar: int, end_bar: int
    ) -> tuple[Fraction, Fraction]:
        if end_bar <= start_bar:
            raise ValueError("Bar range must have positive length")
        return self.bar_start(start_bar), self.bar_start(end_bar)


class TempoRamp(Record):
    """Linear seconds-per-quarter ramp over musical position.

    See the module docstring for the declared integration domain.
    """

    end_at: Rational = Field(gt=0)
    end_bpm: Rational = Field(gt=0)
    shape: Literal["linear_spq_position"] = "linear_spq_position"


class TempoEvent(Record):
    at: Rational = Field(default=Fraction(0), ge=0)
    bpm: Rational = Field(default=Fraction(120), gt=0)
    ramp: TempoRamp | None = None


class TempoMap(Record):
    events: tuple[TempoEvent, ...] = (TempoEvent(),)

    @model_validator(mode="after")
    def check_events(self) -> Self:
        if not self.events:
            raise ValueError("TempoMap requires at least one tempo event")
        if self.events[0].at != 0:
            raise ValueError("The first tempo event must start at position 0")
        for index, event in enumerate(self.events):
            if index:
                previous = self.events[index - 1]
                if event.at <= previous.at:
                    raise ValueError("Tempo events must have strictly increasing positions")
                if previous.ramp is not None and event.at < previous.ramp.end_at:
                    raise ValueError("Tempo event overlaps a preceding ramp")
            if event.ramp is not None and event.ramp.end_at <= event.at:
                raise ValueError("Tempo ramp must end after its start position")
        return self

    def segments(
        self,
    ) -> list[tuple[Fraction, Fraction | None, Fraction, Fraction, str]]:
        result: list[tuple[Fraction, Fraction | None, Fraction, Fraction, str]] = []
        for index, event in enumerate(self.events):
            next_at = self.events[index + 1].at if index + 1 < len(self.events) else None
            if event.ramp is not None:
                end = Fraction(event.ramp.end_at)
                result.append(
                    (Fraction(event.at), end, event.bpm, event.ramp.end_bpm, "ramp")
                )
                if next_at is None or next_at > end:
                    result.append(
                        (end, next_at, event.ramp.end_bpm, event.ramp.end_bpm, "constant")
                    )
            else:
                result.append(
                    (Fraction(event.at), next_at, event.bpm, event.bpm, "constant")
                )
        return result

    @staticmethod
    def _ramp_delta(
        start: Fraction,
        end: Fraction,
        bpm_start: Fraction,
        bpm_end: Fraction,
        position: Fraction,
    ) -> Fraction:
        if position <= start:
            return Fraction(0)
        length = end - start
        if position > end:
            position = end
        dx = position - start
        spq0 = Fraction(60) / bpm_start
        spq1 = Fraction(60) / bpm_end
        return spq0 * dx + (spq1 - spq0) * dx * dx / (2 * length)

    @staticmethod
    def _ramp_inverse(
        start: Fraction,
        end: Fraction,
        bpm_start: Fraction,
        bpm_end: Fraction,
        elapsed: Fraction,
    ) -> Fraction:
        length = end - start
        if elapsed <= 0:
            return start
        spq0 = Fraction(60) / bpm_start
        spq1 = Fraction(60) / bpm_end
        full = (spq0 + spq1) * length / 2
        if elapsed >= full:
            return end
        if spq0 == spq1:
            return start + elapsed / spq0
        a = (spq1 - spq0) / (2 * length)
        b = spq0
        # Solve a*dx^2 + b*dx - elapsed = 0 for the positive root in [0, length].
        discriminant = b * b + 4 * a * elapsed
        with localcontext() as context:
            context.prec = 60
            dec_a = Decimal(a.numerator) / Decimal(a.denominator)
            dec_b = Decimal(b.numerator) / Decimal(b.denominator)
            dec_d = Decimal(discriminant.numerator) / Decimal(discriminant.denominator)
            root = dec_d.sqrt()
            dx = (-dec_b + root) / (2 * dec_a)
            value = Fraction(start) + Fraction(dx)
        value = value.limit_denominator(_INTERIOR_DENOMINATOR)
        return max(start, min(end, value))

    def seconds_at(self, position: Fraction) -> Fraction:
        if position < 0:
            raise ValueError("Position cannot be negative")
        total = Fraction(0)
        pos = Fraction(position)
        for start, end, bpm0, bpm1, shape in self.segments():
            if pos <= start:
                return total
            if shape == "constant":
                if end is None or pos <= end:
                    return total + (pos - start) * 60 / bpm0
                total += (end - start) * 60 / bpm0
            else:
                assert end is not None
                if pos <= end:
                    return total + self._ramp_delta(start, end, bpm0, bpm1, pos)
                total += self._ramp_delta(start, end, bpm0, bpm1, end)
        return total

    def position_at_seconds(self, seconds: Fraction) -> Fraction:
        if seconds < 0:
            raise ValueError("Seconds cannot be negative")
        if seconds == 0:
            return Fraction(0)
        total = Fraction(0)
        for start, end, bpm0, bpm1, shape in self.segments():
            if shape == "constant":
                if end is None:
                    return start + (seconds - total) * bpm0 / 60
                span_time = (end - start) * 60 / bpm0
            else:
                assert end is not None
                span_time = (
                    (Fraction(60) / bpm0 + Fraction(60) / bpm1) * (end - start) / 2
                )
            if seconds <= total + span_time:
                remaining = seconds - total
                if shape == "constant":
                    return start + remaining * bpm0 / 60
                assert end is not None
                return self._ramp_inverse(start, end, bpm0, bpm1, remaining)
            total += span_time
        raise AssertionError("Tempo segments did not cover position")

    def bpm_at(self, position: Fraction) -> Fraction:
        if position < 0:
            raise ValueError("Position cannot be negative")
        for start, end, bpm0, bpm1, shape in self.segments():
            if position < start:
                continue
            if end is not None and position >= end:
                continue
            if shape == "constant":
                return bpm0
            assert end is not None
            spq0 = Fraction(60) / bpm0
            spq1 = Fraction(60) / bpm1
            t = (position - start) / (end - start)
            spq = spq0 + (spq1 - spq0) * t
            return Fraction(60) / spq
        last = self.segments()[-1]
        return last[2]

    def spq_at(self, position: Fraction) -> Fraction:
        return Fraction(60) / self.bpm_at(position)


class TimePoint(Record):
    position: Rational = Field(ge=0)
    seconds: Rational = Field(ge=0)
    frame: int = Field(ge=0)
    sample: int = Field(ge=0)


class BarTimePoint(Record):
    bar: int = Field(ge=0)
    start_position: Rational = Field(ge=0)
    end_position: Rational = Field(gt=0)
    start_seconds: Rational = Field(ge=0)
    end_seconds: Rational = Field(gt=0)
    start_frame: int = Field(ge=0)
    end_frame: int = Field(ge=0)
    start_sample: int = Field(ge=0)
    end_sample: int = Field(ge=0)
    numerator: int = Field(ge=1)
    denominator: int = Field(ge=1)
    pickup: bool = False


class MusicalClock(Record):
    """Meter map + tempo map + picture/audio output clocks."""

    meter: MeterMap = MeterMap()
    tempo: TempoMap = TempoMap()
    fps: Rational = Field(default=Fraction(30), gt=0)
    sample_rate: int = Field(default=48000, gt=0)

    @model_validator(mode="after")
    def check_rates(self) -> Self:
        if not math.isfinite(float(self.fps)) or self.fps <= 0:
            raise ValueError("fps must be a positive finite rational")
        return self

    def seconds_at(self, position: Fraction) -> Fraction:
        return self.tempo.seconds_at(position)

    def position_at_seconds(self, seconds: Fraction) -> Fraction:
        return self.tempo.position_at_seconds(seconds)

    def seconds_to_frame(self, seconds: Fraction) -> int:
        """Nearest absolute picture frame (half-even), from the exact boundary."""
        return round(Fraction(seconds) * self.fps)

    def seconds_to_sample(self, seconds: Fraction) -> int:
        """Nearest absolute sample (half-even), from the exact boundary."""
        return round(Fraction(seconds) * self.sample_rate)

    def frame_to_seconds(self, frame: int) -> Fraction:
        if frame < 0:
            raise ValueError("Frame cannot be negative")
        return Fraction(frame) / self.fps

    def sample_to_seconds(self, sample: int) -> Fraction:
        if sample < 0:
            raise ValueError("Sample cannot be negative")
        return Fraction(sample, self.sample_rate)

    def frame_to_sample(self, frame: int) -> int:
        """Match ``Clock.sample_at``: round absolute frame * rate / fps."""
        if frame < 0:
            raise ValueError("Frame cannot be negative")
        return round(Fraction(frame) * self.sample_rate / self.fps)

    def sample_to_frame(self, sample: int) -> int:
        if sample < 0:
            raise ValueError("Sample cannot be negative")
        return round(Fraction(sample) * self.fps / self.sample_rate)

    def position_frame(self, position: Fraction) -> int:
        return self.seconds_to_frame(self.seconds_at(position))

    def position_sample(self, position: Fraction) -> int:
        return self.seconds_to_sample(self.seconds_at(position))

    def bar_start_position(self, bar: int) -> Fraction:
        return self.meter.bar_start(bar)

    def bar_end_position(self, bar: int) -> Fraction:
        return self.meter.bar_span(bar)[1]

    def bar_start_seconds(self, bar: int) -> Fraction:
        return self.seconds_at(self.meter.bar_start(bar))

    def bar_end_seconds(self, bar: int) -> Fraction:
        return self.seconds_at(self.meter.bar_span(bar)[1])

    def bar_start_frame(self, bar: int) -> int:
        return self.seconds_to_frame(self.bar_start_seconds(bar))

    def bar_start_sample(self, bar: int) -> int:
        return self.seconds_to_sample(self.bar_start_seconds(bar))

    def bar_span_seconds(self, bar: int) -> tuple[Fraction, Fraction]:
        start, end = self.meter.bar_span(bar)
        return self.seconds_at(start), self.seconds_at(end)

    def bar_span_samples(self, bar: int) -> tuple[int, int]:
        start, end = self.bar_span_seconds(bar)
        return self.seconds_to_sample(start), self.seconds_to_sample(end)

    def bar_time_point(self, bar: int) -> BarTimePoint:
        span_start = self.meter.bar_start(bar)
        span_end = self.meter.bar_span(bar)[1]
        start_seconds = self.seconds_at(span_start)
        end_seconds = self.seconds_at(span_end)
        active = self.meter._active_change(span_start)
        return BarTimePoint(
            bar=bar,
            start_position=span_start,
            end_position=span_end,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
            start_frame=self.seconds_to_frame(start_seconds),
            end_frame=self.seconds_to_frame(end_seconds),
            start_sample=self.seconds_to_sample(start_seconds),
            end_sample=self.seconds_to_sample(end_seconds),
            numerator=active.numerator,
            denominator=active.denominator,
            pickup=bar == 0 and self.meter.pickup > 0,
        )

    def position_time_point(self, position: Fraction) -> TimePoint:
        seconds = self.seconds_at(position)
        return TimePoint(
            position=Fraction(position),
            seconds=seconds,
            frame=self.seconds_to_frame(seconds),
            sample=self.seconds_to_sample(seconds),
        )

    def range_samples(self, start_position: Fraction, end_position: Fraction) -> tuple[int, int]:
        if end_position <= start_position:
            raise ValueError("Range must have positive length")
        return self.position_sample(start_position), self.position_sample(end_position)

    def position_at_sample(self, sample: int) -> Fraction:
        """Seek from an absolute sample; interior ramp positions are bounded rational."""
        return self.position_at_seconds(self.sample_to_seconds(sample))

    def position_at_frame(self, frame: int) -> Fraction:
        return self.position_at_seconds(self.frame_to_seconds(frame))

    def clock(self) -> Clock:
        return Clock(fps=self.fps, sample_rate=self.sample_rate)

    def rounding(self) -> dict:
        return {
            "positions": "exact rational quarter notes",
            "seconds_in_constant_sections": "exact rational",
            "seconds_in_ramps": "exact rational in position; inverse seek bounded to 1e-12",
            "frame": "round(seconds * fps), absolute half-even",
            "sample": "round(seconds * sample_rate), absolute half-even",
            "frame_to_sample": "round(frame * sample_rate / fps), matches Clock.sample_at",
        }


def fit_constant_tempo(
    anchors: list[tuple[object, object]] | tuple[tuple[object, object], ...],
) -> TempoMap:
    """Fit piecewise constant tempo from increasing (position, seconds) anchors.

    The first anchor must be position 0 at 0 seconds.  Each span gets a constant
    tempo equal to ``delta_quarters * 60 / delta_seconds``.
    """
    if len(anchors) < 2:
        raise ValueError("At least two anchors are required")
    points: list[tuple[Fraction, Fraction]] = []
    for index, pair in enumerate(anchors):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Anchors are (position, seconds) pairs")
        position = _exact(pair[0], f"anchor {index} position")
        seconds = _exact(pair[1], f"anchor {index} seconds")
        if position < 0 or seconds < 0:
            raise ValueError("Anchor positions and seconds cannot be negative")
        points.append((position, seconds))
    if points[0] != (0, 0):
        raise ValueError("The first anchor must be position 0 at 0 seconds")
    events: list[TempoEvent] = []
    for index in range(len(points) - 1):
        position, seconds = points[index]
        next_position, next_seconds = points[index + 1]
        if next_position <= position:
            raise ValueError("Anchor positions must strictly increase")
        if next_seconds <= seconds:
            raise ValueError("Anchor seconds must strictly increase")
        bpm = (next_position - position) * 60 / (next_seconds - seconds)
        events.append(TempoEvent(at=position, bpm=bpm))
    return TempoMap(events=tuple(events))
