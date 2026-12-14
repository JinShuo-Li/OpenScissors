"""Translate camera switches into ordinary clips with a single continuous master."""

import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Literal

import numpy as np

from .edit import AddTrack, Place
from .model import Id, Project
from .timing import Clock, Frame, Rational, Record


def _envelope(path: Path, seconds: int, start: int = 0):
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            str(start),
            "-i",
            str(path),
            "-t",
            str(seconds),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace")[-1000:])
    audio = np.frombuffer(result.stdout, dtype="<f4")
    if len(audio) < 800:
        raise ValueError("Too little audio for synchronization")
    return np.abs(audio[: len(audio) // 8 * 8].reshape(-1, 8)).mean(axis=1, dtype=np.float64)


def correlate(reference, angle, limit=30000):
    """Positive lag means the same event appears later in the angle file."""
    a, b = reference - reference.mean(), angle - angle.mean()
    norm = np.linalg.norm(a) * np.linalg.norm(b)
    if norm < 1e-8:
        raise ValueError("No sync signal. Supply manual offsets")
    size = 1 << (len(a) + len(b) - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(b, size) * np.fft.rfft(a[::-1], size), size) / norm
    lo = max(0, len(a) - 1 - limit)
    hi = min(len(a) + len(b) - 1, len(a) + limit)
    peak = int(corr[lo:hi].argmax()) + lo
    return Fraction(peak - len(a) + 1, 1000), round(float(corr[peak]), 4)


def _tc(asset):
    if not asset.info.fps or not asset.info.timecode:
        raise ValueError(f"Missing video rate or timecode on {asset.id}")
    clock = Clock(fps=asset.info.fps)
    return clock.frame_at(asset.info.timecode) / clock.fps


def sync(
    project: Project,
    root: Path,
    master: str,
    angles: list[str],
    by: Literal["audio", "timecode"] = "audio",
):
    ref = project.asset(master)
    result = {}
    if by == "audio":
        head = _envelope(root / ref.path, 90)
    for name in angles:
        camera = project.asset(name)
        drift = score = None
        if by == "timecode":
            offset = _tc(ref) - _tc(camera)
        elif by == "audio":
            offset, score = correlate(head, _envelope(root / camera.path, 90))
            start = int(min(ref.duration, camera.duration)) - 90
            if start > 90:
                tail, confidence = correlate(
                    _envelope(root / ref.path, 90, start),
                    _envelope(root / camera.path, 90, start),
                )
                if confidence > 0.25:
                    drift = float(tail - offset) * 1000
        else:
            raise ValueError("Use audio or timecode")
        result[name] = dict(offset=str(offset), score=score, drift_ms=drift)
    return result


class Switch(Record):
    at: Frame
    angle: Id


class Multicam(Record):
    sequence: Id = "main"
    master: Id
    offsets: dict[Id, Rational]
    start: Frame = 0
    end: Frame
    switches: tuple[Switch, ...] = ()
    prefix: Id = "mc"
    grid: bool = False

    def edits(self, project: Project):
        seq = project.sequence(self.sequence)
        ops = []

        def track(name, kind):
            ops.append(AddTrack(sequence=seq.id, track=name, kind=kind))

        def place(name, asset, a, b, key, offset, picture=None):
            ops.append(
                Place(
                    sequence=seq.id,
                    track=name,
                    clip=dict(
                        id=key,
                        asset=asset,
                        span=dict(start=a, end=b),
                        source_in=a / seq.fps + offset,
                        picture=picture or {},
                    ),
                )
            )

        mic = self.prefix + ".master"
        track(mic, "audio")
        place(mic, self.master, self.start, self.end, mic, 0)
        if self.grid:
            if not 1 <= len(self.offsets) <= 4:
                raise ValueError("The camera monitor supports one to four angles")
            for i, (angle, offset) in enumerate(self.offsets.items()):
                name = f"{self.prefix}.v{i}"
                track(name, "video")
                place(
                    name,
                    angle,
                    self.start,
                    self.end,
                    name,
                    offset,
                    dict(x=0.25 + 0.5 * (i % 2), y=0.25 + 0.5 * (i // 2), scale=0.5),
                )
        else:
            name = self.prefix + ".video"
            track(name, "video")
            if not self.switches or self.switches[0].at != self.start:
                raise ValueError("First switch must be at start")
            for i, s in enumerate(self.switches):
                if s.angle not in self.offsets:
                    raise ValueError(f"Missing offset for {s.angle}")
                end = self.switches[i + 1].at if i + 1 < len(self.switches) else self.end
                place(name, s.angle, s.at, end, f"{name}.{i}", self.offsets[s.angle])
        return ops
