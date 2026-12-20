"""Local multi-client timeline collaboration built on the Store revision model.

This is a single-host session protocol, not a distributed CRDT. A broker
serializes optimistic operation batches against Store revisions, records a
durable append-only event log, coordinates advisory per-track locks and
undo/redo ownership, and exposes explicit conflict rebase/propose/reapply and
branch merge options.
"""

from ._collab._broker import CollabBroker, FileCollabBroker
from ._collab._models import (
    ClientError,
    ClientPresence,
    CollabError,
    InvalidRequestError,
    LockConflictError,
    OperationRejectedError,
    OwnershipConflictError,
    ResolutionError,
    RevisionConflictError,
    SelectionState,
    SessionClosedError,
    TrackLock,
    TransportState,
)
from ._collab._protocol import operation_effects, project_diff_resources
from ._collab._session import CollabSession

__all__ = [
    "ClientError",
    "ClientPresence",
    "CollabBroker",
    "CollabError",
    "CollabSession",
    "FileCollabBroker",
    "InvalidRequestError",
    "LockConflictError",
    "OperationRejectedError",
    "OwnershipConflictError",
    "ResolutionError",
    "RevisionConflictError",
    "SelectionState",
    "SessionClosedError",
    "TrackLock",
    "TransportState",
    "operation_effects",
    "project_diff_resources",
]
