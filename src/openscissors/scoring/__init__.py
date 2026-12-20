"""Scoring-to-picture, composition, instruments, mixing and delivery.

The package keeps score, performance and render-plan records strict and JSON
round-trippable, expands repeats and instruments on one rational clock, and
renders through the deterministic original synthesizer and mixer described in
``SCORING.md``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_EXPORTS = {
    "add_commands": (".cli", "add_commands"),
    "execute": (".cli", "execute"),
    "MeterMap": (".clock", "MeterMap"),
    "MusicalClock": (".clock", "MusicalClock"),
    "TempoMap": (".clock", "TempoMap"),
    "Performance": (".models", "Performance"),
    "RenderPlan": (".models", "RenderPlan"),
    "RenderReport": (".models", "RenderReport"),
    "Score": (".models", "Score"),
}

__all__ = [
    "MeterMap",
    "MusicalClock",
    "Performance",
    "RenderPlan",
    "RenderReport",
    "Score",
    "TempoMap",
    "add_commands",
    "execute",
]

if TYPE_CHECKING:
    from .clock import MeterMap as MeterMap
    from .clock import MusicalClock as MusicalClock
    from .clock import TempoMap as TempoMap
    from .models import Performance as Performance
    from .models import RenderPlan as RenderPlan
    from .models import RenderReport as RenderReport
    from .models import Score as Score


def __getattr__(name: str):
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = getattr(importlib.import_module(module_name, __name__), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
