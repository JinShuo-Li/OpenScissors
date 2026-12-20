"""Errors and typed state records for local timeline collaboration."""



from pydantic import Field, model_validator

from ..timing import FrameRange, Record


class CollabError(ValueError):
    """Base error with a stable protocol code and optional details."""

    code = "collab_error"

    def __init__(self, message: str, *, details: dict | None = None, conflict=None):
        super().__init__(message)
        self.details = details or {}
        self.conflict = conflict

    def payload(self) -> dict:
        data = {"code": self.code, "message": str(self)}
        if self.details:
            data["details"] = self.details
        return data


class ClientError(CollabError):
    code = "client_error"


class InvalidRequestError(CollabError):
    code = "invalid_request"


class RevisionConflictError(CollabError):
    code = "revision_conflict"


class LockConflictError(CollabError):
    code = "lock_conflict"


class OwnershipConflictError(CollabError):
    code = "ownership_conflict"


class OperationRejectedError(CollabError):
    code = "operation_rejected"


class ResolutionError(CollabError):
    code = "resolution_error"


class SessionClosedError(CollabError):
    code = "session_closed"


class SelectionState(Record):
    """Ephemeral shared selection state for one client."""

    sequence: str = "main"
    tracks: tuple[str, ...] = ()
    clips: tuple[str, ...] = ()
    range: FrameRange | None = None

    @model_validator(mode="after")
    def _unique(self):
        if len(set(self.tracks)) != len(self.tracks):
            raise ValueError("Selection tracks must be unique")
        if len(set(self.clips)) != len(self.clips):
            raise ValueError("Selection clips must be unique")
        return self


class TransportState(Record):
    """Ephemeral shared transport and playhead state."""

    frame: int = Field(default=0, ge=0)
    playing: bool = False
    loop: bool = True
    rate: float = Field(default=1.0, gt=0.0, le=16.0)
    range: FrameRange | None = None


class ClientPresence(Record):
    client_id: str = Field(min_length=1)
    user: str = ""
    selection: SelectionState = SelectionState()
    transport: TransportState = TransportState()
    updated_seq: int = 0


class TrackLock(Record):
    id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    user: str = ""
    sequence: str = "main"
    track: str = Field(min_length=1)
    span: FrameRange | None = None
    label: str = ""
    protected_ids: tuple[str, ...] = ()


class _ExternalRace(Exception):
    """Internal marker for a Store commit conflict caused by an external writer."""

