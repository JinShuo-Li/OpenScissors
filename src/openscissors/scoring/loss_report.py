"""Structured loss reports for score interchange formats."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, JsonValue

from ..timing import Record

LossCategory = Literal[
    "notation",
    "expression",
    "plugin_state",
    "timing",
    "instrument",
    "routing",
    "other",
]


class LossItem(Record):
    category: LossCategory
    feature: str
    message: str
    severity: Literal["info", "warning"] = "warning"
    preserved: bool = False
    detail: dict[str, JsonValue] = Field(default_factory=dict)


class LossReport(Record):
    """Deterministic declaration of what an interchange conversion preserved or lost."""

    format: Literal["openscissors.scoring.loss_report/1"] = (
        "openscissors.scoring.loss_report/1"
    )
    source_format: Literal["midi", "musicxml"]
    direction: Literal["import", "export"]
    resolution: int | None = None
    source_resolution: int | None = None
    preserved_source_ticks: bool = False
    losses: tuple[LossItem, ...] = ()
    preserved_features: tuple[str, ...] = ()
    note_count: int = Field(default=0, ge=0)
    track_count: int = Field(default=1, ge=0)

    def by_category(self, category: str) -> tuple[LossItem, ...]:
        return tuple(item for item in self.losses if item.category == category)

    def categories(self) -> tuple[str, ...]:
        return tuple(sorted({item.category for item in self.losses}))

    def has_losses(self) -> bool:
        return bool(self.losses)

    def summary(self) -> dict[str, JsonValue]:
        return {
            "format": self.format,
            "source_format": self.source_format,
            "direction": self.direction,
            "resolution": self.resolution,
            "source_resolution": self.source_resolution,
            "preserved_source_ticks": self.preserved_source_ticks,
            "lossless": not any(not item.preserved for item in self.losses),
            "categories": list(self.categories()),
            "losses": [item.model_dump(mode="json") for item in self.losses],
            "preserved_features": list(self.preserved_features),
            "note_count": self.note_count,
            "track_count": self.track_count,
        }


def make_report(
    source_format: Literal["midi", "musicxml"],
    direction: Literal["import", "export"],
    *,
    resolution: int | None,
    source_resolution: int | None = None,
    preserved_source_ticks: bool = False,
    losses: list[LossItem] | tuple[LossItem, ...] = (),
    preserved_features: list[str] | tuple[str, ...] = (),
    note_count: int = 0,
    track_count: int = 1,
) -> LossReport:
    return LossReport(
        source_format=source_format,
        direction=direction,
        resolution=resolution,
        source_resolution=source_resolution,
        preserved_source_ticks=preserved_source_ticks,
        losses=tuple(losses),
        preserved_features=tuple(dict.fromkeys(preserved_features)),
        note_count=note_count,
        track_count=track_count,
    )


__all__ = ["LossCategory", "LossItem", "LossReport", "make_report"]
