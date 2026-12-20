"""OpenScissors editing kernel."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_EXPORTS = {
    "CueWord": (".captions", "CueWord"),
    "ComponentEdit": (".edit", "ComponentEdit"),
    "RetimeSegment": (".edit", "RetimeSegment"),
    "RetimeSegments": (".edit", "RetimeSegments"),
    "Asset": (".model", "Asset"),
    "Clip": (".model", "Clip"),
    "ComponentInstance": (".model", "ComponentInstance"),
    "ComponentSelection": (".model", "ComponentSelection"),
    "Observation": (".model", "Observation"),
    "OwnedField": (".model", "OwnedField"),
    "Project": (".model", "Project"),
    "ProtectedRange": (".model", "ProtectedRange"),
    "Sequence": (".model", "Sequence"),
    "Track": (".model", "Track"),
    "Clock": (".timing", "Clock"),
    "FrameRange": (".timing", "FrameRange"),
}

__all__ = list(_EXPORTS)

if TYPE_CHECKING:
    from .captions import CueWord as CueWord
    from .edit import ComponentEdit as ComponentEdit
    from .edit import RetimeSegment as RetimeSegment
    from .edit import RetimeSegments as RetimeSegments
    from .model import Asset as Asset
    from .model import Clip as Clip
    from .model import ComponentInstance as ComponentInstance
    from .model import ComponentSelection as ComponentSelection
    from .model import Observation as Observation
    from .model import OwnedField as OwnedField
    from .model import Project as Project
    from .model import ProtectedRange as ProtectedRange
    from .model import Sequence as Sequence
    from .model import Track as Track
    from .timing import Clock as Clock
    from .timing import FrameRange as FrameRange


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
