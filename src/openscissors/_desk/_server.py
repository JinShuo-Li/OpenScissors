"""Loopback HTTP handler, server, and CLI wiring for the review desk."""

from __future__ import annotations

import math
import re
from pathlib import Path

from ..live import (
    LiveError,
    LiveServer,
    _etag_matches,
    _LiveHandler,
    _query_int,
    _require_query,
)
from ._constants import DESK_CSP, DESK_HTML_PATH
from ._session import DeskSession


def _query_float(query: dict[str, str], name: str) -> float | None:
    if name not in query:
        return None
    raw = query[name]
    if not re.fullmatch(
        r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", raw
    ):
        raise LiveError(
            400, "invalid_query", f"Query parameter {name} must be a finite number"
        )
    value = float(raw)
    if not math.isfinite(value):
        raise LiveError(
            400, "invalid_query", f"Query parameter {name} must be a finite number"
        )
    return value


_DESK_GET_ONLY = {
    "/api/desk/state",
    "/api/desk/timeline",
    "/api/desk/selection",
    "/api/desk/waveform",
    "/api/desk/filmstrip",
    "/api/desk/filmstrip.png",
    "/api/desk/scenes",
}


class _DeskHandler(_LiveHandler):
    server_version = "OpenScissorsDesk/1"

    def _serve_desk_html(self, query: dict[str, str], *, head: bool):
        _require_query(query, set())
        try:
            data = DESK_HTML_PATH.read_bytes()
        except OSError as exc:
            raise LiveError(
                500,
                "desk_asset_missing",
                f"Review desk HTML is unavailable: {exc}",
            ) from exc
        self._send_bytes(
            200,
            data,
            "text/html; charset=utf-8",
            head=head,
            headers={"Content-Security-Policy": DESK_CSP},
        )

    def _handle_get(
        self, path: str, query: dict[str, str], *, head: bool = False
    ):
        if path == "/":
            self._serve_desk_html(query, head=head)
            return
        if path.startswith("/api/desk/"):
            self._handle_desk_get(path, query, head=head)
            return
        super()._handle_get(path, query, head=head)

    def _handle_desk_get(
        self, path: str, query: dict[str, str], *, head: bool = False
    ):
        session = self.session
        if path == "/api/desk/state":
            _require_query(query, set())
            self._send_json(200, session.desk_state(), head=head)
            return
        if path == "/api/desk/scenes":
            _require_query(query, set())
            self._send_json(200, session.desk_scenes(), head=head)
            return
        if path == "/api/desk/controls":
            _require_query(query, {"scene"})
            if "scene" not in query:
                raise LiveError(
                    400, "invalid_query", "Query parameter scene is required"
                )
            self._send_json(
                200, session.desk_controls(query.get("scene")), head=head
            )
            return
        if path == "/api/desk/timeline":
            _require_query(query, {"sequence"})
            self._send_json(
                200,
                session.desk_timeline(sequence=query.get("sequence")),
                head=head,
            )
            return
        if path == "/api/desk/selection":
            _require_query(query, {"sequence", "frame", "track", "x", "y"})
            self._send_json(
                200,
                session.selection(
                    frame=_query_int(query, "frame"),
                    sequence=query.get("sequence"),
                    track=query.get("track"),
                    x=_query_float(query, "x"),
                    y=_query_float(query, "y"),
                ),
                head=head,
            )
            return
        if path == "/api/desk/waveform":
            _require_query(query, {"sequence", "start", "end", "bins", "solo"})
            bins = _query_int(query, "bins")
            self._send_json(
                200,
                session.waveform(
                    start=_query_int(query, "start"),
                    end=_query_int(query, "end"),
                    sequence=query.get("sequence"),
                    bins=256 if bins is None else bins,
                    solo=query.get("solo"),
                ),
                head=head,
            )
            return
        if path == "/api/desk/filmstrip":
            _require_query(query, {"sequence", "start", "end", "count", "width"})
            count = _query_int(query, "count")
            width = _query_int(query, "width")
            self._send_json(
                200,
                session.filmstrip(
                    start=_query_int(query, "start"),
                    end=_query_int(query, "end"),
                    sequence=query.get("sequence"),
                    count=8 if count is None else count,
                    width=160 if width is None else width,
                ),
                head=head,
            )
            return
        if path == "/api/desk/filmstrip.png":
            _require_query(
                query, {"sequence", "start", "end", "count", "width", "columns"}
            )
            count = _query_int(query, "count")
            width = _query_int(query, "width")
            artifact = session.filmstrip_png(
                start=_query_int(query, "start"),
                end=_query_int(query, "end"),
                sequence=query.get("sequence"),
                count=8 if count is None else count,
                width=160 if width is None else width,
                columns=_query_int(query, "columns"),
            )
            if _etag_matches(
                self.headers.get("If-None-Match"), artifact["etag"]
            ):
                self.send_response(304)
                self.send_header("ETag", f'"{artifact["etag"]}"')
                self._security_headers()
                self.end_headers()
                return
            self._send_bytes(
                200,
                artifact["data"],
                "image/png",
                head=head,
                etag=artifact["etag"],
            )
            return
        if path == "/api/desk/annotations":
            _require_query(
                query, {"sequence", "frame", "scope", "client_id"}
            )
            self._send_json(
                200,
                session.list_annotations(
                    sequence=query.get("sequence"),
                    frame=_query_int(query, "frame"),
                    scope=query.get("scope", "all"),
                    client_id=query.get("client_id"),
                ),
                head=head,
            )
            return
        match = re.fullmatch(r"/api/desk/annotations/([^/]+)", path)
        if match:
            _require_query(query, {"client_id"})
            self._send_json(
                200,
                session.get_annotation(
                    match.group(1), client_id=query.get("client_id")
                ),
                head=head,
            )
            return
        if path == "/api/desk/candidates":
            _require_query(query, {"status", "sequence"})
            self._send_json(
                200,
                session.list_candidates(
                    status=query.get("status"),
                    sequence=query.get("sequence"),
                ),
                head=head,
            )
            return
        match = re.fullmatch(r"/api/desk/candidates/([^/]+)/media", path)
        if match:
            _require_query(query, {"side"})
            if "side" not in query:
                raise LiveError(
                    400, "invalid_query", "Query parameter side is required"
                )
            info = session.candidate_media(match.group(1), query.get("side"))
            self._send_media(info, head=head)
            return
        match = re.fullmatch(r"/api/desk/candidates/([^/]+)", path)
        if match:
            _require_query(query, set())
            self._send_json(
                200, session.get_candidate(match.group(1)), head=head
            )
            return
        if path == "/api/desk/handoff":
            _require_query(query, {"sequence", "limit", "direction"})
            self._send_json(
                200,
                session.list_handoffs(
                    sequence=query.get("sequence"),
                    limit=_query_int(query, "limit"),
                    direction=query.get("direction"),
                ),
                head=head,
            )
            return
        match = re.fullmatch(r"/api/desk/handoff/([^/]+)", path)
        if match:
            _require_query(query, set())
            self._send_json(
                200, session.get_handoff(match.group(1)), head=head
            )
            return
        raise LiveError(404, "not_found", f"Unknown endpoint: {path}")

    def _handle_post(self, path: str, query: dict[str, str]):
        if path.startswith("/api/desk/"):
            if path in _DESK_GET_ONLY or re.fullmatch(
                r"/api/desk/candidates/[^/]+/media", path
            ):
                raise LiveError(
                    405, "method_not_allowed", "Use GET for this endpoint"
                )
            session = self.session
            if path == "/api/desk/annotations":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.create_annotation(body))
                return
            match = re.fullmatch(r"/api/desk/annotations/([^/]+)", path)
            if match:
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(
                    200, session.update_annotation(match.group(1), body)
                )
                return
            if path == "/api/desk/candidates":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.create_candidate(body))
                return
            match = re.fullmatch(r"/api/desk/candidates/([^/]+)", path)
            if match:
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(
                    200, session.candidate_action(match.group(1), body)
                )
                return
            if path == "/api/desk/handoff":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.create_handoff(body))
                return
            if path == "/api/desk/controls":
                _require_query(query, set())
                body = self._read_json_body()
                self._send_json(200, session.patch_scene_controls(body))
                return
            if re.fullmatch(r"/api/desk/handoff/[^/]+", path):
                raise LiveError(
                    405,
                    "method_not_allowed",
                    "Handoff records are append-only; create a new handoff instead",
                )
            raise LiveError(404, "not_found", f"Unknown endpoint: {path}")
        super()._handle_post(path, query)


class DeskServer(LiveServer):
    """Loopback-only review desk server sharing the live preview core."""

    session_class = DeskSession
    handler_class = _DeskHandler


def add_commands(commands):
    """Register the optional `desk` CLI command on an argparse subparsers object."""
    cli = commands.add_parser(
        "desk",
        help="Open the opt-in loopback-only browser review desk",
    )
    cli.add_argument("--sequence", default="main")
    cli.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback host (127.0.0.1 or ::1)",
    )
    cli.add_argument("--port", type=int, default=0)
    cli.add_argument(
        "--range", dest="window", nargs=2, type=int, metavar=("START", "END")
    )
    cli.add_argument("--session-dir", type=Path)
    cli.add_argument("--session-id")
    cli.add_argument("--poll-interval", type=float, default=0.1)
    cli.add_argument("--collab-log", type=Path)
    cli.add_argument("--collab-session-id")
    cli.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="Open the desk URL in the default browser",
    )
    return cli

