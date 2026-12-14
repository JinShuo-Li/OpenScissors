"""Stereo signal flow. All offsets are derived from absolute sample positions."""

from typing import TYPE_CHECKING

from pydantic import Field

from .timing import Frame, Record

if TYPE_CHECKING:
    from .model import Clip, Sequence


class Mix(Record):
    gain_db: float = Field(default=0, ge=-100, le=48)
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
            parts.append(emit("".join(samples), filters))
        buses[t.id] = emit(mix(parts), t.mix.filters(seq, 0, seq.duration_frames))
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
    nodes.append(mix(outputs) + ",".join(chain) + "[a]")
    return ";".join(nodes)
