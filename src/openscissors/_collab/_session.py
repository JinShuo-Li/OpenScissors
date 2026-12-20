"""Core CollabSession composing state, operation, and lock/branch mixins."""


import re
import threading
from pathlib import Path
from uuid import uuid4

from ..store import Store
from ._session_locks import _CollabLocksMixin
from ._session_ops import _CollabOpsMixin
from ._session_state import _CollabStateMixin


class CollabSession(_CollabStateMixin, _CollabOpsMixin, _CollabLocksMixin):
    """Serialized local collaboration state around one Store file."""

    PROTOCOL = "openscissors.collab/1"
    EVENT_FORMAT = "openscissors.collab.event/1"
    SNAPSHOT_FORMAT = "openscissors.collab.snapshot/1"
    HISTORY_LIMIT = 32

    def __init__(
        self,
        store: Store,
        *,
        session_id: str | None = None,
        log_path: Path | str | None = None,
        root: Path | str | None = None,
    ):
        self.store = store
        self.root = Path(root or store.path.parent).resolve()
        self._lock = threading.RLock()
        self._subscribers: list = []
        if session_id is not None and (
            not isinstance(session_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", session_id)
        ):
            raise ValueError("Invalid collaboration session_id")
        if log_path is None:
            sid = session_id or uuid4().hex
            self.log_path = (
                self.root / ".osc" / "collab" / f"{sid}.jsonl"
            ).resolve()
            self.session_id = sid
        else:
            candidate = Path(log_path)
            if not candidate.is_absolute():
                candidate = self.root / candidate
            self.log_path = candidate.resolve()
            self.session_id = session_id or ""
        self._reset_state()
        if self.log_path.exists():
            self._load_log(session_id)
            current = self.store.load()
            replayed = self._replayed_revision
            if replayed is None or current.revision == replayed:
                self._last_project = current
                self._observed_revision = current.revision
            else:
                self._last_project = None
                self._observed_revision = replayed
                with self._lock:
                    self._sync_external()
        else:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.session_id:
                self.session_id = uuid4().hex
            document = self.store.document()
            self._last_project = document.current
            self._observed_revision = document.current.revision
            self._emit(
                "session_opened",
                protocol=self.PROTOCOL,
                base_revision=document.current.revision,
                undo_depth=len(document.undo),
                redo_depth=len(document.redo),
            )


    def close(self, client_id: str | None = None) -> dict:
        with self._lock:
            if self._closed:
                return {"closed": True, "event_seq": self._seq}
            if client_id is not None:
                self._require_client(client_id)
            self._emit("session_closed", client_id=client_id)
            return {
                "closed": True,
                "event_seq": self._seq,
                "snapshot": self._snapshot_unlocked(),
            }

