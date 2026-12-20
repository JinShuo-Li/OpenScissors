"""Loopback-only browser review desk built on the live preview server.

The desk exposes a self-contained browser UI (``desk.html``), timeline and
selection resolution, waveform and filmstrip endpoints, local annotations
with explicit sharing, candidate edit previews that apply through the shared
edit engine and Store, and durable handoff records. Every endpoint binds to a
loopback address only and reuses the live server's host, query and body
guards.
"""

import sys

from ._desk._constants import (
    DESK_ANNOTATION_FORMAT,
    DESK_ANNOTATIONS_FORMAT,
    DESK_CANDIDATE_FORMAT,
    DESK_CANDIDATES_FORMAT,
    DESK_CONTROLS_FORMAT,
    DESK_CONTROLS_PATCH_FORMAT,
    DESK_COORDINATES_FORMAT,
    DESK_CSP,
    DESK_FILMSTRIP_FORMAT,
    DESK_HANDOFF_FORMAT,
    DESK_HANDOFFS_FORMAT,
    DESK_HTML_PATH,
    DESK_PROTOCOL,
    DESK_REFERENCE_FORMAT,
    DESK_SCENES_FORMAT,
    DESK_SELECTION_FORMAT,
    DESK_STATE_FORMAT,
    DESK_TIMELINE_FORMAT,
    DESK_WAVEFORM_FORMAT,
    HANDOFF_ID,
    IDENTIFIER,
    MAX_ANNOTATIONS,
    MAX_CANDIDATES,
    MAX_COMMENT,
    MAX_HANDOFFS,
    SPACES,
)
from ._desk._geometry import (
    map_geometry,
    map_point,
    normalized_to_pixel,
    pixel_to_normalized,
    proxy_scale,
    reframe_window,
)
from ._desk._persistence import compact_reference, desk_paths, load_annotations, load_handoffs
from ._desk._server import DeskServer, add_commands
from ._desk._session import DeskSession
from .store import Store
from .timing import FrameRange


def execute(store: Store, args) -> dict:
    """Run the review desk until interrupted; intended for CLI wiring."""
    collab_broker = None
    collab_log = getattr(args, "collab_log", None)
    if collab_log is not None:
        from .collab import FileCollabBroker

        collab_broker = FileCollabBroker(
            store.path,
            collab_log,
            session_id=getattr(args, "collab_session_id", None),
            root=store.path.parent,
        )
    window = None
    raw_window = getattr(args, "window", None)
    if raw_window is not None:
        try:
            window = FrameRange(start=raw_window[0], end=raw_window[1])
        except ValueError as exc:
            raise ValueError(f"Invalid --range: {exc}") from exc
    server = DeskServer(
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
    url = server.url
    print(f"OpenScissors review desk: {url}", file=sys.stderr, flush=True)
    if getattr(args, "open_browser", False):
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:
            pass
    try:
        while not server.stopped and server._thread is not None:
            server._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return {
        "url": url,
        "stopped": True,
        "desk": True,
        "session_id": server.session.session_id,
    }

__all__ = [
    "DESK_ANNOTATIONS_FORMAT",
    "DESK_ANNOTATION_FORMAT",
    "DESK_CANDIDATES_FORMAT",
    "DESK_CANDIDATE_FORMAT",
    "DESK_CONTROLS_FORMAT",
    "DESK_CONTROLS_PATCH_FORMAT",
    "DESK_COORDINATES_FORMAT",
    "DESK_CSP",
    "DESK_FILMSTRIP_FORMAT",
    "DESK_HANDOFFS_FORMAT",
    "DESK_HANDOFF_FORMAT",
    "DESK_HTML_PATH",
    "DESK_PROTOCOL",
    "DESK_REFERENCE_FORMAT",
    "DESK_SCENES_FORMAT",
    "DESK_SELECTION_FORMAT",
    "DESK_STATE_FORMAT",
    "DESK_TIMELINE_FORMAT",
    "DESK_WAVEFORM_FORMAT",
    "DeskServer",
    "DeskSession",
    "HANDOFF_ID",
    "IDENTIFIER",
    "MAX_ANNOTATIONS",
    "MAX_CANDIDATES",
    "MAX_COMMENT",
    "MAX_HANDOFFS",
    "SPACES",
    "add_commands",
    "compact_reference",
    "desk_paths",
    "execute",
    "load_annotations",
    "load_handoffs",
    "map_geometry",
    "map_point",
    "normalized_to_pixel",
    "pixel_to_normalized",
    "proxy_scale",
    "reframe_window",
]
