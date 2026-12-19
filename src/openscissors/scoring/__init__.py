"""Scoring-to-picture, composition, instruments, mixing and delivery.

The package keeps score, performance and render-plan records strict and JSON
round-trippable, expands repeats and instruments on one rational clock, and
renders through the deterministic original synthesizer and mixer described in
``SCORING.md``.
"""

from __future__ import annotations

from .cli import add_commands, execute
from .clock import MeterMap, MusicalClock, TempoMap
from .models import (
    Performance,
    RenderPlan,
    RenderReport,
    Score,
)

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
