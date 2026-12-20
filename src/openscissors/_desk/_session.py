"""Core DeskSession composing scene, media, annotation, candidate, and handoff mixins."""

from __future__ import annotations

from pathlib import Path

from filelock import FileLock

from ..live import (
    LiveError,
    LiveSession,
)
from ..store import Store
from ..timing import FrameRange
from ._annotations import _DeskAnnotationsMixin
from ._candidates import _DeskCandidatesMixin
from ._constants import DESK_ANNOTATIONS_FORMAT, DESK_CANDIDATES_FORMAT, DESK_HANDOFFS_FORMAT
from ._handoffs import _DeskHandoffsMixin
from ._media import _DeskMediaMixin
from ._persistence import _load_records, _read_json_file, _write_json_atomic, desk_paths
from ._scenes import _DeskScenesMixin


class DeskSession(
    _DeskScenesMixin,
    _DeskMediaMixin,
    _DeskAnnotationsMixin,
    _DeskCandidatesMixin,
    _DeskHandoffsMixin,
    LiveSession,
):
    """Live session extended with desk review state."""

    def __init__(
        self,
        store: Store,
        *,
        sequence: str = "main",
        session_id: str | None = None,
        root: Path | str | None = None,
        session_dir: Path | str | None = None,
        default_window: FrameRange | dict | None = None,
        collab_broker=None,
        annotations_path: Path | str | None = None,
        handoffs_path: Path | str | None = None,
        candidates_path: Path | str | None = None,
    ):
        super().__init__(
            store,
            sequence=sequence,
            session_id=session_id,
            root=root,
            session_dir=session_dir,
            default_window=default_window,
            collab_broker=collab_broker,
        )
        default_annotations, default_handoffs = desk_paths(self.root)
        self.annotations_path = self._desk_store_path(
            annotations_path, default_annotations, "annotations_path"
        )
        self.handoffs_path = self._desk_store_path(
            handoffs_path, default_handoffs, "handoffs_path"
        )
        self.candidates_path = self._desk_store_path(
            candidates_path, self.session_dir / "candidates.json", "candidates_path"
        )
        for path in (self.annotations_path, self.handoffs_path, self.candidates_path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._annotation_lock = FileLock(f"{self.annotations_path}.lock", timeout=10)
        self._handoff_lock = FileLock(f"{self.handoffs_path}.lock", timeout=10)
        self._waveforms: dict[str, dict] = {}
        self._filmstrips: dict[str, dict] = {}
        self._candidates: dict[str, dict] = {}
        if self.candidates_path.is_file():
            data = _read_json_file(self.candidates_path)
            if (
                not isinstance(data, dict)
                or data.get("format") != DESK_CANDIDATES_FORMAT
                or not isinstance(data.get("candidates"), list)
            ):
                raise ValueError("Invalid candidates store format")
            for record in data["candidates"]:
                if not isinstance(record, dict) or not isinstance(record.get("id"), str):
                    raise ValueError("Invalid candidate record")
                self._candidates[record["id"]] = record


    def _desk_store_path(self, value, default: Path, label: str) -> Path:
        if value is None:
            return default.resolve()
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.root) or resolved == self.root:
            raise ValueError(f"{label} must be a file inside the project root")
        return resolved


    def _read_annotations_file(self) -> list[dict]:
        try:
            return _load_records(
                self.annotations_path, DESK_ANNOTATIONS_FORMAT, "annotations"
            )
        except ValueError as exc:
            raise LiveError(500, "storage_error", str(exc)) from exc


    def _write_annotations_file(self, records: list[dict]) -> None:
        _write_json_atomic(
            self.annotations_path,
            {"format": DESK_ANNOTATIONS_FORMAT, "annotations": records},
        )


    def _read_handoffs_file(self) -> list[dict]:
        try:
            return _load_records(
                self.handoffs_path, DESK_HANDOFFS_FORMAT, "handoffs"
            )
        except ValueError as exc:
            raise LiveError(500, "storage_error", str(exc)) from exc


    def _write_handoffs_file(self, records: list[dict]) -> None:
        _write_json_atomic(
            self.handoffs_path,
            {"format": DESK_HANDOFFS_FORMAT, "handoffs": records},
        )


    def _save_candidates_file(self) -> None:
        _write_json_atomic(
            self.candidates_path,
            {
                "format": DESK_CANDIDATES_FORMAT,
                "candidates": list(self._candidates.values()),
            },
        )


    def _sequence_or_404(self, project, name: str | None):
        name = name or self.sequence
        return name, self._require_sequence(project, name)

