"""Thread-safe and file-backed collaboration session brokers."""


import json
import threading
from pathlib import Path

from filelock import FileLock

from ..store import Store
from ._models import CollabError, InvalidRequestError
from ._protocol import _validate_request
from ._session import CollabSession


class CollabBroker:
    """Pure JSON request dispatcher for an in-process CollabSession."""

    def __init__(self, session: CollabSession):
        self.session = session

    def subscribe(self, listener):
        return self.session.subscribe(listener)

    def _dispatch(self, request: dict) -> dict:
        action = request.get("action")
        if not isinstance(action, str) or not action:
            raise InvalidRequestError("Request requires an action string")
        s = self.session
        if action == "join":
            _validate_request(
                request,
                {"client_id", "user", "metadata", "selection", "transport", "after_seq"},
                {"client_id"},
            )
            return s.join(
                request["client_id"],
                user=request.get("user", ""),
                metadata=request.get("metadata"),
                selection=request.get("selection"),
                transport=request.get("transport"),
                after_seq=request.get("after_seq"),
            )
        if action == "rejoin":
            _validate_request(
                request,
                {"client_id", "user", "selection", "transport", "after_seq"},
                {"client_id"},
            )
            return s.rejoin(
                request["client_id"],
                user=request.get("user", ""),
                selection=request.get("selection"),
                transport=request.get("transport"),
                after_seq=request.get("after_seq"),
            )
        if action == "leave":
            _validate_request(request, {"client_id"}, {"client_id"})
            return s.leave(request["client_id"])
        if action == "presence":
            _validate_request(
                request,
                {
                    "client_id",
                    "selection",
                    "transport",
                    "frame",
                    "playhead",
                    "playing",
                    "loop",
                    "rate",
                    "range",
                },
                {"client_id"},
            )
            return s.update_presence(
                request["client_id"],
                selection=request.get("selection"),
                transport=request.get("transport"),
                frame=request.get("frame"),
                playhead=request.get("playhead"),
                playing=request.get("playing"),
                loop=request.get("loop"),
                rate=request.get("rate"),
                range=request.get("range"),
            )
        if action == "snapshot":
            _validate_request(request, {"client_id"}, set())
            return s.snapshot()
        if action == "events":
            _validate_request(
                request, {"after_seq", "kinds", "limit"}, set()
            )
            events = s.events(
                after_seq=request.get("after_seq"),
                kinds=request.get("kinds"),
                limit=request.get("limit"),
            )
            return {"event_seq": s.event_seq, "events": events}
        if action == "submit":
            _validate_request(
                request,
                {"client_id", "operations", "expected_revision", "policy"},
                {"client_id", "operations"},
            )
            return s.submit(
                request["client_id"],
                request["operations"],
                expected_revision=request.get("expected_revision"),
                policy=request.get("policy", "strict"),
            )
        if action == "project":
            _validate_request(
                request,
                {"operations", "base_revision", "client_id"},
                {"operations"},
            )
            return s.project_operations(
                request["operations"],
                base_revision=request.get("base_revision"),
                client_id=request.get("client_id"),
            )
        if action == "resolve":
            _validate_request(
                request,
                {"conflict_id", "client_id", "resolution", "operations", "force"},
                {"conflict_id", "client_id"},
            )
            return s.resolve_conflict(
                request["conflict_id"],
                request["client_id"],
                action=request.get("resolution", "apply"),
                operations=request.get("operations"),
                force=request.get("force", False),
            )
        if action == "reapply":
            _validate_request(
                request,
                {"conflict_id", "client_id", "operations", "force"},
                {"conflict_id", "client_id"},
            )
            return s.reapply_conflict(
                request["conflict_id"],
                request["client_id"],
                operations=request.get("operations"),
                force=request.get("force", False),
            )
        if action in ("lock", "acquire_lock"):
            _validate_request(
                request,
                {
                    "client_id",
                    "track",
                    "sequence",
                    "span",
                    "range",
                    "label",
                    "lock_id",
                },
                {"client_id", "track"},
            )
            if "span" in request and "range" in request:
                raise InvalidRequestError("Provide span or range, not both")
            return s.acquire_lock(
                request["client_id"],
                request["track"],
                sequence=request.get("sequence", "main"),
                span=request.get("span", request.get("range")),
                label=request.get("label", ""),
                lock_id=request.get("lock_id"),
            )
        if action in ("unlock", "release_lock"):
            _validate_request(
                request,
                {"client_id", "lock_id", "track", "sequence", "force"},
                {"client_id"},
            )
            return s.release_lock(
                request["client_id"],
                lock_id=request.get("lock_id"),
                track=request.get("track"),
                sequence=request.get("sequence", "main"),
                force=request.get("force", False),
            )
        if action == "locks":
            _validate_request(request, set(), set())
            return {"locks": s.locks()}
        if action in ("undo", "redo"):
            _validate_request(
                request,
                {"client_id", "expected_revision", "force"},
                {"client_id"},
            )
            operation = s.undo if action == "undo" else s.redo
            return operation(
                request["client_id"],
                expected_revision=request.get("expected_revision"),
                force=request.get("force", False),
            )
        if action == "create_branch":
            _validate_request(
                request, {"client_id", "name", "expected_revision"}, {"client_id", "name"}
            )
            return s.create_branch(
                request["client_id"],
                request["name"],
                expected_revision=request.get("expected_revision"),
            )
        if action == "edit_branch":
            _validate_request(
                request,
                {"client_id", "name", "operations", "expected_revision"},
                {"client_id", "name", "operations"},
            )
            return s.edit_branch(
                request["client_id"],
                request["name"],
                request["operations"],
                expected_revision=request.get("expected_revision"),
            )
        if action == "merge_branch":
            _validate_request(
                request,
                {"client_id", "name", "mode", "expected_revision", "remove"},
                {"client_id", "name"},
            )
            return s.merge_branch(
                request["client_id"],
                request["name"],
                mode=request.get("mode", "promote"),
                expected_revision=request.get("expected_revision"),
                remove=request.get("remove", False),
            )
        if action == "delete_branch":
            _validate_request(
                request, {"client_id", "name"}, {"client_id", "name"}
            )
            return s.delete_branch(request["client_id"], request["name"])
        if action == "close":
            _validate_request(request, {"client_id"}, set())
            return s.close(request.get("client_id"))
        raise InvalidRequestError(f"Unknown collaboration action: {action}")

    def handle(self, request: dict) -> dict:
        if not isinstance(request, dict):
            return {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "Request must be a JSON object",
                },
            }
        try:
            result = self._dispatch(request)
        except CollabError as exc:
            response = {"ok": False, "error": exc.payload()}
            if exc.conflict is not None:
                response["conflict"] = exc.conflict
            return response
        except (ValueError, TypeError) as exc:
            return {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": str(exc),
                },
            }
        except OSError as exc:
            return {
                "ok": False,
                "error": {"code": "io_error", "message": str(exc)},
            }
        response = {"ok": True}
        response.update(result)
        return response


class FileCollabBroker:
    """Local file-backed broker: each request reloads the durable JSONL log.

    The broker uses an exclusive file lock and a fresh Store-backed session per
    request so independent local processes can share the log without guessing
    at concurrent in-memory state. It is still a single-host design with no
    distributed consensus, authentication or network transport.
    """

    def __init__(
        self,
        store_path: Path | str,
        log_path: Path | str,
        *,
        session_id: str | None = None,
        root: Path | str | None = None,
    ):
        self.store_path = Path(store_path).resolve()
        self.root = Path(root).resolve() if root is not None else self.store_path.parent
        raw_log = Path(log_path)
        if not raw_log.is_absolute():
            raw_log = self.root / raw_log
        self.log_path = raw_log.resolve()
        self.session_id = session_id or self.log_path.stem or "local"
        self.lock = FileLock(str(self.log_path) + ".lock", timeout=10)
        self._local = threading.RLock()

    def handle(self, request: dict) -> dict:
        with self._local, self.lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            session = CollabSession(
                Store(self.store_path),
                session_id=self.session_id,
                log_path=self.log_path,
                root=self.root,
            )
            return CollabBroker(session).handle(request)

    def events(self) -> list[dict]:
        with self._local, self.lock:
            if not self.log_path.is_file():
                return []
            events = []
            for line in self.log_path.read_text(encoding="utf8").splitlines():
                if line.strip():
                    events.append(json.loads(line))
            return events

