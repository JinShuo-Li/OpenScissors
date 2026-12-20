"""Loopback HTTP server, request handler, and CLI wiring for live preview."""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .._common import reject_json_constant as _reject_json_constant
from ..store import Store
from ..timing import FrameRange
from ._protocol import (
    _INDEX_HTML,
    MAX_BODY,
    NO_STORE_HEADERS,
    LiveError,
    _body_int,
    _collab_handle_broker,
    _collab_http_status,
    _copy,
    _etag_matches,
    _host_header_is_loopback,
    _loopback_host,
    _parse_query,
    _query_int,
    _require_query,
)
from ._session import LiveSession


class _LiveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

    def __init__(self, address, handler, live):
        self.live = live
        super().__init__(address, handler)


class _LiveHTTPServerV6(_LiveHTTPServer):
    address_family = socket.AF_INET6


class _LiveHandler(BaseHTTPRequestHandler):
    server_version = "OpenScissorsLive/1"
    sys_version = ""

    def log_message(self, format, *args):
        return

    @property
    def live(self):
        return self.server.live

    @property
    def session(self) -> LiveSession:
        return self.server.live.session

    def _security_headers(self, *, no_store: bool = True):
        for key, value in NO_STORE_HEADERS.items():
            if key == "Cache-Control" and not no_store:
                continue
            self.send_header(key, value)

    def _send_json(self, status: int, payload: dict, *, head: bool = False, headers=None):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self._security_headers()
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        *,
        head: bool = False,
        etag: str | None = None,
        headers=None,
    ):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if etag:
            self.send_header("ETag", f'"{etag}"')
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self._security_headers()
        self.end_headers()
        if not head:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_error(self, error: LiveError, *, head: bool = False, extra_headers=None):
        payload = error.payload()
        if extra_headers is None:
            self._send_json(error.status, payload, head=head)
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf8")
            self.send_response(error.status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in extra_headers.items():
                self.send_header(key, value)
            self._security_headers()
            self.end_headers()
            if not head:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

    def _send_media(self, info: dict, *, head: bool = False):
        path: Path = info["path"]
        total = int(info["bytes"])
        etag = str(info["etag"])
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Accept-Ranges", "bytes")
            self._security_headers()
            self.end_headers()
            return
        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        use_range = range_header is not None and (
            if_range is None or _etag_matches(if_range, etag)
        )
        status = 200
        start = 0
        end = total - 1
        if use_range:
            spec = range_header.strip()
            valid = spec.startswith("bytes=") and "," not in spec
            payload = spec[6:].strip() if valid else ""
            if valid and payload.startswith("-"):
                suffix_text = payload[1:]
                if suffix_text.isdigit():
                    suffix = int(suffix_text)
                    if suffix <= 0 or total == 0:
                        valid = False
                    else:
                        start = max(0, total - suffix)
                        end = total - 1
                else:
                    valid = False
            elif valid and "-" in payload:
                left, right = payload.split("-", 1)
                if left.isdigit() and (right == "" or right.isdigit()):
                    start = int(left)
                    end = total - 1 if right == "" else int(right)
                    if total == 0 or start >= total or end < start:
                        valid = False
                    else:
                        end = min(end, total - 1)
                else:
                    valid = False
            else:
                valid = False
            if not valid:
                self._send_error(
                    LiveError(
                        416,
                        "invalid_range",
                        "Requested byte range is not satisfiable",
                    ),
                    head=head,
                    extra_headers={"Content-Range": f"bytes */{total}"},
                )
                return
            status = 206
        length = max(0, end - start + 1) if total else 0
        self.send_response(status)
        self.send_header("Content-Type", info["content_type"])
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", f'"{etag}"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self._security_headers()
        self.end_headers()
        if head or length == 0:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _parse_path_and_query(self):
        parsed = urlsplit(self.path)
        try:
            decoded = unquote(parsed.path, errors="strict")
        except UnicodeDecodeError as exc:
            raise LiveError(400, "invalid_path", "Path is not valid UTF-8") from exc
        if "\x00" in decoded or "\\" in decoded:
            raise LiveError(400, "invalid_path", "Invalid path characters")
        if any(segment == ".." for segment in decoded.split("/")):
            raise LiveError(400, "path_escape", "Parent path traversal is not allowed")
        return decoded, _parse_query(parsed.query)

    def _read_json_body(self) -> dict:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise LiveError(
                400, "content_length_required", "Content-Length header is required"
            )
        try:
            length = int(length_header)
        except ValueError as exc:
            raise LiveError(
                400, "invalid_content_length", "Invalid Content-Length"
            ) from exc
        if length < 0:
            raise LiveError(400, "invalid_content_length", "Invalid Content-Length")
        if length > MAX_BODY:
            raise LiveError(
                413,
                "payload_too_large",
                f"Request body exceeds {MAX_BODY} bytes",
            )
        content_type = self.headers.get("Content-Type", "")
        if content_type and "json" not in content_type.lower():
            raise LiveError(
                415, "unsupported_media_type", "Content-Type must be application/json"
            )
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise LiveError(400, "incomplete_body", "Request body is incomplete")
        try:
            text = raw.decode("utf8")
            data = json.loads(text, parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise LiveError(
                400, "invalid_json", f"Invalid JSON body: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise LiveError(
                400, "invalid_json", "JSON request body must be an object"
            )
        return data

    def _serve_sse(self, query: dict[str, str], *, collab: bool = False):
        since_header = self.headers.get("Last-Event-ID")
        query_since = None
        if "since" in query:
            raw = query["since"]
            if not re.fullmatch(r"\d+", raw):
                raise LiveError(
                    400, "invalid_query", "since must be a non-negative integer"
                )
            query_since = int(raw)
        header_since = None
        if since_header is not None:
            stripped = since_header.strip()
            if not re.fullmatch(r"\d+", stripped):
                raise LiveError(
                    400,
                    "invalid_query",
                    "Last-Event-ID must be a non-negative integer",
                )
            header_since = int(stripped)
        if collab:
            kinds = {"collab"}
            _require_query(query, {"since"})
        else:
            _require_query(query, {"since", "kinds"})
            kinds = None
            if "kinds" in query:
                parsed_kinds = {
                    item.strip() for item in query["kinds"].split(",") if item.strip()
                }
                if not parsed_kinds:
                    raise LiveError(
                        400, "invalid_query", "kinds must name at least one event kind"
                    )
                kinds = parsed_kinds
        self.session.refresh()
        hub = self.session.hub
        explicit_since = (
            header_since if header_since is not None else query_since
        )
        since = hub.last_seq if explicit_since is None else explicit_since
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._security_headers(no_store=False)
        self.end_headers()
        hello = {
            "session_id": self.session.session_id,
            "revision": self.session.revision,
            "digest": self.session.digest,
            "event_seq": hub.last_seq,
            "since": since,
            "collab": collab,
        }
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.write(
                (
                    "event: hello\n"
                    f"data: {json.dumps(hello, ensure_ascii=False)}\n\n"
                ).encode()
            )
            self.wfile.flush()
            last_seq = since
            heartbeat = max(0.1, float(self.live.sse_heartbeat))
            next_heartbeat = time.monotonic() + heartbeat
            while True:
                pending, closed = hub.wait(last_seq, timeout=0.25)
                if pending:
                    largest = max(event["seq"] for event in pending)
                    for event in pending:
                        if kinds is not None and event["kind"] not in kinds:
                            continue
                        data = json.dumps(
                            event, ensure_ascii=False, allow_nan=False
                        )
                        self.wfile.write(
                            (
                                f"id: {event['seq']}\n"
                                f"event: {event['kind']}\n"
                                f"data: {data}\n\n"
                            ).encode()
                        )
                    self.wfile.flush()
                    last_seq = max(last_seq, largest)
                if closed and not pending:
                    break
                if closed:
                    continue
                if not pending:
                    now = time.monotonic()
                    if now >= next_heartbeat:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        next_heartbeat = now + heartbeat
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _handle_get(self, path: str, query: dict[str, str], *, head: bool = False):
        if path == "/":
            _require_query(query, set())
            data = _INDEX_HTML.encode("utf8")
            self._send_bytes(
                200,
                data,
                "text/html; charset=utf-8",
                head=head,
                headers={
                    "Content-Security-Policy": (
                        "default-src 'self'; script-src 'unsafe-inline'; "
                        "style-src 'unsafe-inline'; img-src 'self' data:; "
                        "media-src 'self'; connect-src 'self'"
                    )
                },
            )
            return
        if path == "/api/index":
            _require_query(query, set())
            self._send_json(200, self.session.index(), head=head)
            return
        if path == "/api/manifest":
            _require_query(query, {"sequence", "start", "end"})
            data = self.session.manifest(
                start=_query_int(query, "start"),
                end=_query_int(query, "end"),
                sequence=query.get("sequence"),
            )
            self._send_json(200, data, head=head)
            return
        if path == "/api/media":
            _require_query(query, {"sequence", "start", "end", "key"})
            info = self.session.media_lookup(
                start=_query_int(query, "start"),
                end=_query_int(query, "end"),
                sequence=query.get("sequence"),
                key=query.get("key"),
            )
            self._send_media(info, head=head)
            return
        frame_match = re.fullmatch(r"/api/frame/(\d+)", path)
        if frame_match:
            _require_query(query, {"sequence"})
            frame = int(frame_match.group(1))
            artifact = self.session.frame_artifact(
                frame, sequence=query.get("sequence")
            )
            if _etag_matches(self.headers.get("If-None-Match"), artifact["etag"]):
                self.send_response(304)
                self.send_header("ETag", f'"{artifact["etag"]}"')
                self._security_headers()
                self.end_headers()
                return
            self._send_bytes(
                200,
                artifact["data"],
                artifact["content_type"],
                head=head,
                etag=artifact["etag"],
            )
            return
        thumb_match = re.fullmatch(r"/api/thumbnail/(\d+)", path)
        if thumb_match:
            _require_query(query, {"sequence", "w"})
            frame = int(thumb_match.group(1))
            width_text = query.get("w", "320")
            if not re.fullmatch(r"\d+", width_text):
                raise LiveError(
                    400, "invalid_query", "Thumbnail width w must be an integer"
                )
            artifact = self.session.thumbnail_artifact(
                frame, sequence=query.get("sequence"), width=int(width_text)
            )
            if _etag_matches(self.headers.get("If-None-Match"), artifact["etag"]):
                self.send_response(304)
                self.send_header("ETag", f'"{artifact["etag"]}"')
                self._security_headers()
                self.end_headers()
                return
            self._send_bytes(
                200,
                artifact["data"],
                artifact["content_type"],
                head=head,
                etag=artifact["etag"],
            )
            return
        if path == "/api/events":
            if head:
                raise LiveError(405, "method_not_allowed", "Use GET for SSE")
            self._serve_sse(query)
            return
        if path == "/api/collab/state":
            _require_query(query, set())
            if self.session.collab_broker is None:
                raise LiveError(
                    404,
                    "collaboration_disabled",
                    "No collaboration broker is attached to this live server",
                )
            result = self.live.handle_collab({"action": "snapshot"})
            status = _collab_http_status(result)
            self._send_json(status, result, head=head)
            return
        if path == "/api/collab/events":
            if head:
                raise LiveError(405, "method_not_allowed", "Use GET for SSE")
            if self.session.collab_broker is None:
                raise LiveError(
                    404,
                    "collaboration_disabled",
                    "No collaboration broker is attached to this live server",
                )
            self._serve_sse(query, collab=True)
            return
        if path in ("/api/render", "/api/collab"):
            raise LiveError(
                405,
                "method_not_allowed",
                "Use POST for this endpoint",
            )
        raise LiveError(404, "not_found", f"Unknown endpoint: {path}")

    def _handle_post(self, path: str, query: dict[str, str]):
        if path == "/api/render":
            _require_query(query, set())
            data = self._read_json_body()
            allowed = {"sequence", "start", "end", "force"}
            unknown = set(data) - allowed
            if unknown:
                raise LiveError(
                    400,
                    "invalid_request",
                    "Unknown request field(s): " + ", ".join(sorted(unknown)),
                )
            force = data.get("force", False)
            if not isinstance(force, bool):
                raise LiveError(400, "invalid_request", "force must be a boolean")
            result = self.session.render_preview(
                start=_body_int(data, "start"),
                end=_body_int(data, "end"),
                sequence=data.get("sequence"),
                force=force,
            )
            self._send_json(200, result)
            return
        if path == "/api/collab":
            _require_query(query, set())
            if self.session.collab_broker is None:
                raise LiveError(
                    404,
                    "collaboration_disabled",
                    "No collaboration broker is attached to this live server",
                )
            request = self._read_json_body()
            result = self.live.handle_collab(request)
            self._send_json(_collab_http_status(result), result)
            return
        known_get = {
            "/",
            "/api/index",
            "/api/manifest",
            "/api/media",
            "/api/events",
            "/api/collab/state",
            "/api/collab/events",
        }
        if (
            path in known_get
            or re.fullmatch(r"/api/frame/\d+", path)
            or re.fullmatch(r"/api/thumbnail/\d+", path)
        ):
            raise LiveError(405, "method_not_allowed", "Use GET for this endpoint")
        raise LiveError(404, "not_found", f"Unknown endpoint: {path}")

    def _dispatch(self, method: str):
        head = method == "HEAD"
        if not _host_header_is_loopback(self.headers.get("Host")):
            self._send_error(
                LiveError(
                    403,
                    "invalid_host",
                    "Requests must use a loopback Host header",
                )
            )
            return
        try:
            path, query = self._parse_path_and_query()
            if method in ("GET", "HEAD"):
                self._handle_get(path, query, head=head)
            elif method == "POST":
                self._handle_post(path, query)
            else:
                raise LiveError(
                    405,
                    "method_not_allowed",
                    "Unsupported HTTP method",
                )
        except LiveError as exc:
            self._send_error(exc, head=head)
        except (ValueError, TypeError) as exc:
            self._send_error(
                LiveError(400, "invalid_request", str(exc)), head=head
            )
        except Exception:
            self._send_error(
                LiveError(500, "internal_error", "Internal preview server error"),
                head=head,
            )

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")


class LiveServer:
    """Loopback-only preview server with a background revision watcher."""

    session_class = LiveSession
    handler_class = _LiveHandler

    def __init__(
        self,
        store: Store,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        sequence: str = "main",
        root: Path | str | None = None,
        session_dir: Path | str | None = None,
        default_window: FrameRange | dict | None = None,
        poll_interval: float = 0.1,
        collab_broker=None,
        session_id: str | None = None,
        sse_heartbeat: float = 15.0,
    ):
        self.store = store
        self.host = _loopback_host(host)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer between 0 and 65535")
        self.bind_port = port
        self.port: int | None = None
        if not isinstance(poll_interval, (int, float)) or poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self.poll_interval = float(poll_interval)
        if not isinstance(sse_heartbeat, (int, float)) or sse_heartbeat <= 0:
            raise ValueError("sse_heartbeat must be positive")
        self.sse_heartbeat = float(sse_heartbeat)
        self.session = self.session_class(
            store,
            sequence=sequence,
            session_id=session_id,
            root=root,
            session_dir=session_dir,
            default_window=default_window,
            collab_broker=collab_broker,
        )
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._httpd = None
        self._thread: threading.Thread | None = None
        self._watcher: threading.Thread | None = None
        self._started = False
        self._stopped = False
        self._collab_subscribed = False
        self._collab_unsubscribe = None
        self.watcher_error: str | None = None

    @property
    def url(self) -> str:
        if self.port is None:
            raise RuntimeError("Server has not been started")
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def stopped(self) -> bool:
        return self._stopped

    def _attach_collab(self):
        broker = self.session.collab_broker
        subscribe = getattr(broker, "subscribe", None)
        if not callable(subscribe):
            return

        def listener(event):
            try:
                self.session.hub.publish(
                    "collab",
                    revision=self.session.revision,
                    action=event.get("kind"),
                    event=_copy(event),
                    ok=True,
                )
                if event.get("kind") in {
                    "operation_applied",
                    "undo_applied",
                    "redo_applied",
                    "external_change",
                }:
                    self.session.refresh()
            except Exception:
                pass

        unsubscribe = subscribe(listener)
        if callable(unsubscribe):
            self._collab_unsubscribe = unsubscribe
            self._collab_subscribed = True
        elif subscribe is not None and not hasattr(broker, "session"):
            self._collab_subscribed = True

    def handle_collab(self, request: dict) -> dict:
        broker = self.session.collab_broker
        if broker is None:
            raise LiveError(
                404,
                "collaboration_disabled",
                "No collaboration broker is attached to this live server",
            )
        result = _collab_handle_broker(broker, request)
        try:
            self.session.refresh()
        except Exception:
            pass
        if not self._collab_subscribed:
            action = request.get("action") if isinstance(request, dict) else None
            self.session.hub.publish(
                "collab",
                revision=self.session.revision,
                action=action,
                ok=bool(result.get("ok")),
                summary=True,
                response_revision=result.get("revision"),
                error=(result.get("error") or {}).get("code")
                if isinstance(result, dict)
                else None,
            )
        return result

    def start(self) -> LiveServer:
        if self._stopped:
            raise RuntimeError("LiveServer cannot be restarted after stop")
        if self._started:
            return self
        try:
            self.session.refresh()
        except OSError:
            pass
        server_cls = _LiveHTTPServerV6 if ":" in self.host else _LiveHTTPServer
        try:
            httpd = server_cls(
                (self.host, self.bind_port), self.handler_class, self
            )
        except OSError:
            self.session.close()
            self._stopped = True
            self._done_event.set()
            raise
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._started = True
        self._attach_collab()
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"openscissors-live-http-{self.port}",
            daemon=True,
        )
        self._watcher = threading.Thread(
            target=self._watch,
            name=f"openscissors-live-watch-{self.port}",
            daemon=True,
        )
        self._thread.start()
        self._watcher.start()
        return self

    def _watch(self):
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.session.refresh()
                self.watcher_error = None
            except Exception as exc:
                self.watcher_error = f"{type(exc).__name__}: {exc}"
                self.session.record_watcher_error(exc)

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()
        try:
            self.session.hub.publish(
                "shutdown",
                revision=self.session.revision,
                reason="server_stopped",
            )
        except Exception:
            pass
        self.session.close()
        httpd = self._httpd
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if self._watcher is not None:
            self._watcher.join(timeout=2.0)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        unsub = self._collab_unsubscribe
        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass
            self._collab_unsubscribe = None
        self._done_event.set()

    close = stop

    def wait(self):
        self._done_event.wait()

    def __enter__(self) -> LiveServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False


def add_commands(commands):
    """Register the optional `live` CLI command on an argparse subparsers object."""
    cli = commands.add_parser(
        "live",
        help="Serve an opt-in loopback-only live preview over HTTP/SSE",
    )
    cli.add_argument("--sequence", default="main")
    cli.add_argument("--host", default="127.0.0.1", help="Loopback host (127.0.0.1 or ::1)")
    cli.add_argument("--port", type=int, default=0)
    cli.add_argument("--range", dest="window", nargs=2, type=int, metavar=("START", "END"))
    cli.add_argument("--session-dir", type=Path)
    cli.add_argument("--session-id")
    cli.add_argument("--poll-interval", type=float, default=0.1)
    cli.add_argument("--collab-log", type=Path)
    cli.add_argument("--collab-session-id")
    return cli


def execute(store: Store, args) -> dict:
    """Run the live server until interrupted; intended for CLI wiring."""
    collab_broker = None
    collab_log = getattr(args, "collab_log", None)
    if collab_log is not None:
        from ..collab import FileCollabBroker

        collab_broker = FileCollabBroker(
            store.path,
            collab_log,
            session_id=getattr(args, "collab_session_id", None),
            root=store.path.parent,
        )
    window = None
    raw_window = getattr(args, "window", None)
    if raw_window is not None:
        window = FrameRange(start=raw_window[0], end=raw_window[1])
    server = LiveServer(
        store,
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 0),
        sequence=getattr(args, "sequence", "main"),
        session_dir=getattr(args, "session_dir", None),
        session_id=getattr(args, "session_id", None),
        default_window=window,
        poll_interval=getattr(args, "poll_interval", 0.1),
        collab_broker=collab_broker,
    )
    server.start()
    try:
        while not server.stopped and server._thread is not None:
            server._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return {
        "url": server.url,
        "stopped": True,
        "session_id": server.session.session_id,
    }

