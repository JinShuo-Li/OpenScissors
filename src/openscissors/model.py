"""Immutable edit data. Timeline spans use frames, source offsets use exact seconds."""

from collections.abc import Iterable
from fractions import Fraction
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, model_validator

from .timing import Clock, Count, Frame, FrameRange, Rational, Record

Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")]
Kind = Literal["video", "audio"]


class MediaInfo(Record):
    fps: Rational | None = None
    width: int | None = None
    height: int | None = None
    rotation: int = 0
    aspect: str | None = None
    color: str | None = None
    transfer: str | None = None
    layout: str | None = None
    timecode: str | None = None
    fingerprint: str | None = None


class Asset(Record):
    info: MediaInfo = MediaInfo()
    bin: str = ""
    tags: tuple[str, ...] = ()
    rating: int = Field(default=0, ge=0, le=5)
    proxy: str | None = None
    id: Id
    path: str = Field(min_length=1)
    duration: Rational = Field(gt=0)
    streams: tuple[Kind, ...] = Field(min_length=1)


class Clip(Record):
    id: Id
    asset: Id
    span: FrameRange
    source_in: Rational = Field(default=Fraction(0), ge=0)

    def source_time(self, frame: int, fps: Fraction) -> Fraction:
        """Map an edit boundary, including the exclusive end, to source seconds."""
        if not self.span.start <= frame <= self.span.end:
            raise ValueError(f"Frame {frame} is outside clip {self.id}")
        return self.source_in + (frame - self.span.start) / fps


class Track(Record):
    id: Id
    kind: Kind
    locked: StrictBool = False
    clips: tuple[Clip, ...] = ()

    @model_validator(mode="after")
    def check_order(self) -> Self:
        for left, right in zip(self.clips, self.clips[1:], strict=False):
            if left.span.end > right.span.start:
                raise ValueError(
                    f"Unordered or overlapping clips on {self.id}: {left.id}, {right.id}"
                )
        return self


def _unique(ids: Iterable[str], kind: str) -> None:
    seen = set()
    for key in ids:
        if key in seen:
            raise ValueError(f"Duplicate {kind} ID: {key}")
        seen.add(key)


class Sequence(Clock):
    id: Id
    width: Count = 1920
    height: Count = 1080
    tracks: tuple[Track, ...] = ()

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        _unique((t.id for t in self.tracks), "track")
        _unique((c.id for t in self.tracks for c in t.clips), "clip")
        return self

    @property
    def duration_frames(self) -> int:
        return max((t.clips[-1].span.end for t in self.tracks if t.clips), default=0)


class Project(Record):
    schema_version: Literal[1] = 1
    revision: Frame = 0
    assets: tuple[Asset, ...] = ()
    sequences: tuple[Sequence, ...] = ()

    def asset(self, name: str) -> Asset:
        for asset in self.assets:
            if asset.id == name:
                return asset
        raise ValueError(f"Unknown asset: {name}")

    def sequence(self, name: str) -> Sequence:
        for seq in self.sequences:
            if seq.id == name:
                return seq
        raise ValueError(f"Unknown sequence: {name}")

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        _unique((a.id for a in self.assets), "asset")
        _unique((s.id for s in self.sequences), "sequence")
        assets = {a.id: a for a in self.assets}
        for seq in self.sequences:
            for track in seq.tracks:
                for clip in track.clips:
                    asset = assets.get(clip.asset)
                    if asset is None:
                        raise ValueError(f"Unknown asset: {clip.asset}")
                    if track.kind not in asset.streams:
                        raise ValueError(f"Asset {asset.id} has no {track.kind} stream")
                    if clip.source_time(clip.span.end, seq.fps) > asset.duration:
                        raise ValueError(f"Clip {clip.id} exceeds asset {asset.id}")
        return self
