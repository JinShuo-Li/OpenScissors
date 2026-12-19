"""Stereo signal flow. All offsets are derived from absolute sample positions."""

from bisect import bisect_right
from fractions import Fraction
from typing import TYPE_CHECKING, Self

from pydantic import Field, model_validator

from .timing import Frame, Rational, Record

if TYPE_CHECKING:
    from .model import Clip, Sequence


class GainKey(Record):
    """A timeline-second gain key, quantized to the absolute sample clock at render."""

    at: Rational = Field(default=Fraction(0), ge=0)
    gain_db: float = Field(default=0, ge=-100, le=48)


class Mix(Record):
    gain_db: float = Field(default=0, ge=-100, le=48)
    gain_keys: tuple[GainKey, ...] = ()
    pan: float = Field(default=0, ge=-1, le=1)
    highpass: int = Field(default=0, ge=0, le=20000)
    # Low shelf, presence and high shelf in dB.
    eq: tuple[float, float, float] = (0, 0, 0)
    denoise: bool = False
    deess: bool = False
    compress: bool = False
    limit: bool = False
    fade_in: Frame = 0
    fade_out: Frame = 0

    @model_validator(mode="after")
    def check_gain_keys(self) -> Self:
        for left, right in zip(self.gain_keys, self.gain_keys[1:], strict=False):
            if left.at >= right.at:
                raise ValueError("Gain keys must have strictly increasing timeline times")
        return self

    def filters(self, seq: "Sequence", start: int, end: int) -> list[str]:
        chain = []
        if self.highpass:
            chain.append(f"highpass=f={self.highpass}")
        if self.denoise:
            chain.append("afftdn=nr=10:nf=-45")
        if self.deess:
            chain.append("deesser=i=0.35")
        for param, gain in zip(
            ("bass=f=120", "equalizer=f=2500:t=q:w=1", "treble=f=8000"), self.eq, strict=True
        ):
            if gain:
                chain.append(f"{param}:g={gain}")
        if self.compress:
            chain.append("acompressor=threshold=0.125:ratio=3:attack=10:release=150")
        if self.gain_db:
            chain.append(f"volume={self.gain_db}dB")
        if self.pan:
            chain.append(
                f"pan=stereo|c0={min(1, 1 - self.pan)}*c0|c1={min(1, 1 + self.pan)}*c1"
            )
        if self.limit:
            chain.append("alimiter=limit=0.95:level=0:latency=1")
        for direction, n in [("in", self.fade_in), ("out", self.fade_out)]:
            if n:
                n = min(n, end - start)
                first = start if direction == "in" else end - n
                offset = seq.sample_at(first) - seq.sample_at(start)
                samples = seq.sample_at(first + n) - seq.sample_at(first)
                chain.append(f"afade=t={direction}:ss={offset}:ns={samples}")
        return chain


def _tempo(rate: float) -> list[str]:
    if not 0 < rate < float("inf"):
        raise ValueError("Invalid audio tempo")
    chain = []
    while rate > 2:
        chain.append("atempo=2")
        rate /= 2
    while rate < 0.5:
        chain.append("atempo=0.5")
        rate *= 2
    if rate != 1:
        chain.append(f"atempo={rate:.12g}")
    return chain


def _segments(c: "Clip", seq: "Sequence"):
    """Approximate ramps with short constant-tempo sections, pin every endpoint."""
    step = max(1, round(seq.fps / 4)) if c.end_rate is not None else c.span.length
    for a in range(c.span.start, c.span.end, step):
        b = min(a + step, c.span.end)
        x, y = c.map_time(a, seq.fps), c.map_time(b, seq.fps)
        n = seq.sample_at(b) - seq.sample_at(a)
        speed = abs(y - x) * seq.fps / (b - a)
        if not speed:
            yield None, n
            continue
        lo, hi = sorted((x, y))
        sample = round(lo * seq.sample_rate)
        length = round(hi * seq.sample_rate) - sample
        if speed == 1 and x < y:
            sample = max(0, seq.sample_at(a) + round((x - a / seq.fps) * seq.sample_rate))
            length = n
        chain = [
            f"aresample={seq.sample_rate}",
            "aformat=channel_layouts=stereo",
            f"atrim=start_sample={sample}:end_sample={sample + length}",
            "asetpts=PTS-STARTPTS",
        ]
        if x > y:
            chain.append("areverse")
        chain.extend(_tempo(float(speed)))
        yield chain, n


def sample_boundaries(keys: tuple[GainKey, ...] | list[GainKey], sample_rate: int) -> list[int]:
    return [round(key.at * sample_rate) for key in keys]


def gain_db_at(
    keys: tuple[GainKey, ...] | list[GainKey], sample: int, sample_rate: int
) -> float:
    """Piecewise-linear dB envelope evaluated on the exact absolute sample clock."""
    if not keys:
        return 0.0
    points = sample_boundaries(keys, sample_rate)
    index = bisect_right(points, sample) - 1
    if index < 0:
        return keys[0].gain_db
    if index >= len(keys) - 1:
        return keys[-1].gain_db
    left, right = points[index], points[index + 1]
    t = (sample - left) / (right - left)
    return keys[index].gain_db + t * (keys[index + 1].gain_db - keys[index].gain_db)


def _fmt_number(value: float) -> str:
    text = f"{value:.12g}"
    return "0" if text in ("-0", "-0.0") else text


def _envelope_expression(mix: Mix, sample_rate: int, total: int) -> str | None:
    keys = mix.gain_keys
    if not keys:
        return None
    points = sample_boundaries(keys, sample_rate)
    if any(b <= a for a, b in zip(points, points[1:], strict=False)):
        raise ValueError("Gain keys must be separated by at least one sample")
    gains = [10 ** (key.gain_db / 20) for key in keys]
    if len(keys) == 1:
        return _fmt_number(gains[0])
    expression = _fmt_number(gains[-1])
    for index in range(len(keys) - 2, -1, -1):
        left, right = points[index], points[index + 1]
        db_left, db_right = keys[index].gain_db, keys[index + 1].gain_db
        if db_left == db_right:
            segment = _fmt_number(gains[index])
        else:
            slope = (db_right - db_left) / (right - left)
            segment = (
                f"pow(10,({_fmt_number(db_left)}+({_fmt_number(slope)})*"
                f"(n-{left}))/20)"
            )
        expression = f"if(lt(n,{right}),{segment},{expression})"
    first = points[0]
    expression = f"if(lt(n,{first}),{_fmt_number(gains[0])},{expression})"
    return expression


def _seconds(value: object, name: str) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{name} must be seconds as a number or rational string")
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"{name} must be finite")
        return Fraction(str(value))
    return Fraction(value)


class DuckEnvelope(Record):
    keys: tuple[GainKey, ...] = ()
    sample_rate: int = Field(default=48000, gt=0)
    boundaries: tuple[int, ...] = ()
    missing_lead_in: bool = False
    start_clamped: bool = False
    end_clamped: bool = False


def duck_envelope(
    speech_seconds,
    *,
    lead_ms: float = 100,
    attack_ms: float = 80,
    reduction_db: float = 8,
    hold_ms: float = 250,
    release_ms: float = 600,
    duration=None,
    sample_rate: int = 48000,
) -> DuckEnvelope:
    """Build a piecewise-linear dB ducking envelope from speech source regions.

    Overlapping ducks combine by taking the strongest reduction, so brief gaps
    bridge automatically. Times are clamped to [0, duration] when duration is
    supplied; a clipped pre-roll is reported as a missing lead-in.
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if reduction_db < 0 or reduction_db > 100:
        raise ValueError("reduction_db must lie between 0 and 100")
    if lead_ms < 0 or hold_ms < 0:
        raise ValueError("lead_ms and hold_ms cannot be negative")
    if attack_ms <= 0 or release_ms <= 0:
        raise ValueError("attack_ms and release_ms must be positive")

    def milliseconds(value, name):
        return _seconds(value, name) / 1000

    lead = milliseconds(lead_ms, "lead_ms")
    attack = milliseconds(attack_ms, "attack_ms")
    reduction = _seconds(reduction_db, "reduction_db")
    hold = milliseconds(hold_ms, "hold_ms")
    release = milliseconds(release_ms, "release_ms")
    limit = None if duration is None else _seconds(duration, "duration")
    if limit is not None and limit <= 0:
        raise ValueError("duration must be positive")
    regions = []
    for item in speech_seconds:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("Speech regions must be [start, end] pairs")
        first = _seconds(item[0], "speech start")
        last = _seconds(item[1], "speech end")
        if last <= first:
            raise ValueError("Speech regions require end after start")
        if limit is not None:
            first = max(Fraction(0), min(first, limit))
            last = max(Fraction(0), min(last, limit))
            if last <= first:
                continue
        regions.append((first, last))
    if not regions:
        return DuckEnvelope(sample_rate=sample_rate)

    shapes = []
    missing_lead_in = False
    end_clamped = False
    for first, last in regions:
        a = first - lead
        b = a + attack
        c = last + hold
        if c < b:
            c = b
        d = c + release
        if a < 0:
            missing_lead_in = True
        if limit is not None and d > limit:
            end_clamped = True
        shapes.append((a, b, c, d))

    def value(shape, moment: Fraction) -> Fraction:
        a, b, c, d = shape
        if moment <= a or moment >= d:
            return Fraction(0)
        if moment < b:
            return reduction * (moment - a) / (b - a)
        if moment <= c:
            return reduction
        return reduction * (d - moment) / (d - c)

    if reduction == 0:
        starts = [max(Fraction(0), shape[0]) for shape in shapes]
        ends = [shape[3] for shape in shapes]
        if limit is not None:
            starts = [min(s, limit) for s in starts]
            ends = [min(e, limit) for e in ends]
        start = max(Fraction(0), min(starts))
        end = min(ends) if limit is None else max(limit, min(ends))
        if end < start:
            end = start
        times = [start, end] if end > start else [start]
        keys = tuple(GainKey(at=moment, gain_db=0.0) for moment in times)
        boundaries = tuple(sample_boundaries(keys, sample_rate))
        return DuckEnvelope(
            keys=keys,
            sample_rate=sample_rate,
            boundaries=boundaries,
            missing_lead_in=missing_lead_in,
            start_clamped=missing_lead_in,
            end_clamped=end_clamped,
        )

    breakpoints = {Fraction(0)} if any(shape[0] < 0 for shape in shapes) else set()
    for shape in shapes:
        for moment in shape:
            if moment >= 0 and (limit is None or moment <= limit):
                breakpoints.add(moment)
            elif moment < 0 and limit is None:
                pass
    if not breakpoints:
        return DuckEnvelope(sample_rate=sample_rate)
    ordered = sorted(breakpoints)
    upper = limit if limit is not None else max(shape[3] for shape in shapes)
    all_points = set(ordered)
    for left, right in zip(ordered, ordered[1:], strict=False):
        if left >= upper:
            break
        lines = []
        for shape in shapes:
            if shape[0] <= right and shape[3] >= left:
                vl = value(shape, left)
                vr = value(shape, right)
                if right == left:
                    continue
                slope = (vr - vl) / (right - left)
                lines.append((slope, vl - slope * left))
        for i in range(len(lines)):
            for j in range(i + 1, len(lines)):
                slope_a, intercept_a = lines[i]
                slope_b, intercept_b = lines[j]
                if slope_a == slope_b:
                    continue
                crossing = (intercept_b - intercept_a) / (slope_a - slope_b)
                if left < crossing < right:
                    all_points.add(crossing)
    if limit is not None and limit > 0:
        # Include a final key so clamping preserves the value at the media end.
        if any(value(shape, limit) > 0 for shape in shapes):
            all_points.add(limit)
    points = sorted(
        moment for moment in all_points if moment >= 0 and (limit is None or moment <= limit)
    )
    if not points:
        return DuckEnvelope(sample_rate=sample_rate)
    envelope = [
        (moment, max((value(shape, moment) for shape in shapes), default=Fraction(0)))
        for moment in points
    ]
    if missing_lead_in and envelope and envelope[0][0] > 0:
        envelope.insert(0, (Fraction(0), Fraction(0)))
    simplified = []
    for moment, level in envelope:
        if not simplified:
            simplified.append((moment, level))
            continue
        if moment == simplified[-1][0]:
            if level > simplified[-1][1]:
                simplified[-1] = (moment, level)
            continue
        simplified.append((moment, level))
    changed = True
    while changed and len(simplified) > 2:
        changed = False
        kept = [simplified[0]]
        for i in range(1, len(simplified) - 1):
            left = kept[-1]
            middle = simplified[i]
            right = simplified[i + 1]
            expected = left[1] + (right[1] - left[1]) * (middle[0] - left[0]) / (
                right[0] - left[0]
            )
            if abs(expected - middle[1]) <= Fraction(1, 10**9):
                changed = True
                continue
            kept.append(middle)
        kept.append(simplified[-1])
        simplified = kept
    keys = tuple(
        GainKey(at=moment, gain_db=round(float(-level), 9)) for moment, level in simplified
    )
    boundaries = tuple(sample_boundaries(keys, sample_rate))
    return DuckEnvelope(
        keys=keys,
        sample_rate=sample_rate,
        boundaries=boundaries,
        missing_lead_in=missing_lead_in,
        start_clamped=missing_lead_in,
        end_clamped=end_clamped,
    )


def graph(
    seq: "Sequence", inputs: dict[str, int], start: int, end: int, solo: str | None = None
) -> str:
    rate = seq.sample_rate
    total = seq.sample_at(seq.duration_frames)
    nodes = []

    def emit(source, filters):
        label = f"[n{len(nodes)}]"
        nodes.append(source + (",".join(filters) or "anull") + label)
        return label

    def silence(n):
        return emit("", [f"anullsrc=r={rate}:cl=stereo", f"atrim=end_sample={n}"])

    def mix(parts):
        return emit("".join(parts), [f"amix=inputs={len(parts)}:duration=first:normalize=0"])

    def envelope(label, mix_settings):
        expression = _envelope_expression(mix_settings, rate, total)
        if expression is None:
            return label
        env_label = f"[e{len(nodes)}]"
        nodes.append(
            f"aevalsrc=exprs='{expression}|{expression}':s={rate}:c=stereo,"
            f"apad=whole_len={total},atrim=end_sample={total}{env_label}"
        )
        out_label = f"[e{len(nodes)}]"
        nodes.append(f"{label}{env_label}amultiply{out_label}")
        return out_label

    tracks = [t for t in seq.tracks if t.kind == "audio" and not t.muted]
    if solo and not any(t.id == solo for t in tracks):
        raise ValueError(f"Unknown or muted audio track: {solo}")
    buses = {}
    for t in tracks:
        parts = [silence(total)]
        for c in t.clips:
            if not c.enabled or c.span.start >= end:
                continue
            samples = []
            for chain, n in _segments(c, seq):
                samples.append(
                    silence(n)
                    if chain is None
                    else emit(
                        f"[{inputs[c.asset]}:a:0]",
                        [*chain, f"apad=whole_len={n}", f"atrim=end_sample={n}"],
                    )
                )
            filters = c.mix.filters(seq, c.span.start, c.span.end)
            if len(samples) > 1:
                filters.insert(0, f"concat=n={len(samples)}:v=0:a=1")
            filters.append(f"adelay={seq.sample_at(c.span.start)}S:all=1")
            clip_label = emit("".join(samples), filters)
            parts.append(envelope(clip_label, c.mix))
        bus = emit(mix(parts), t.mix.filters(seq, 0, seq.duration_frames))
        buses[t.id] = envelope(bus, t.mix)
    # Keys tap the post-fader, pre-duck signal. One key may feed several tracks.
    keys = {}
    for t in tracks:
        if t.duck_by in buses:
            key = t.duck_by
            tap = f"[tap{len(keys)}]"
            buses[key] = emit(buses[key], ["asplit=2"])
            nodes[-1] += tap
            keys[t.id] = tap
    outputs = [silence(total)]
    for t in tracks:
        bus = buses[t.id]
        if t.id in keys:
            bus = emit(
                bus + keys[t.id],
                ["sidechaincompress=threshold=0.03:ratio=6:attack=15:release=320"],
            )
        if solo and t.id != solo:
            nodes.append(bus + "anullsink")
        else:
            outputs.append(bus)
    mixed = mix(outputs)
    if not solo:
        mixed = envelope(mixed, seq.master)
    chain = seq.master.filters(seq, 0, seq.duration_frames) if not solo else []
    if seq.lufs is not None and not solo:
        chain.extend([f"loudnorm=I={seq.lufs}:TP=-1.5:LRA=11", f"aresample={rate}"])
    chain.extend(
        [
            f"apad=whole_len={total}",
            f"atrim=start_sample={seq.sample_at(start)}:end_sample={seq.sample_at(end)}",
            "asetpts=PTS-STARTPTS",
        ]
    )
    nodes.append(mixed + ",".join(chain) + "[a]")
    return ";".join(nodes)


def merge_gain_envelopes(
    base: tuple[GainKey, ...] | list[GainKey],
    added: tuple[GainKey, ...] | list[GainKey],
    sample_rate: int = 48000,
) -> tuple[GainKey, ...]:
    """Add two dB envelopes on the exact sample clock without losing either layer."""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    base_keys = list(base)
    added_keys = list(added)
    if not base_keys:
        return tuple(added_keys)
    if not added_keys:
        return tuple(base_keys)
    points = sorted(
        set(sample_boundaries(base_keys, sample_rate))
        | set(sample_boundaries(added_keys, sample_rate))
    )
    if any(b <= a for a, b in zip(points, points[1:], strict=False)):
        raise ValueError("Gain keys must be separated by at least one sample")
    keys = []
    for sample in points:
        total = gain_db_at(base_keys, sample, sample_rate) + gain_db_at(
            added_keys, sample, sample_rate
        )
        keys.append(GainKey(at=Fraction(sample, sample_rate), gain_db=round(total, 9)))
    return tuple(keys)
