"""Opt-in local live preview server for OpenScissors.

The server binds explicitly to a loopback address only, renders preview media
through the existing planner/renderer, serves project revision metadata,
range previews, frames, thumbnails and SSE events, and can optionally relay a
local collaboration broker. Ordinary project editing never requires it.
"""

from ._live._http import LiveServer, add_commands, execute
from ._live._http import _LiveHandler as _LiveHandler
from ._live._protocol import (
    EVENT_FORMAT,
    INDEX_FORMAT,
    KEY_PATTERN,
    MANIFEST_FORMAT,
    MAX_BODY,
    NO_STORE_HEADERS,
    PROTOCOL,
    SESSION_PATTERN,
    EventHub,
    LiveError,
)
from ._live._protocol import _copy as _copy
from ._live._protocol import _etag_matches as _etag_matches
from ._live._protocol import _json_range as _json_range
from ._live._protocol import _query_int as _query_int
from ._live._protocol import _require_query as _require_query
from ._live._protocol import _sha256_text as _sha256_text
from ._live._session import LiveSession

__all__ = [
    "EVENT_FORMAT",
    "EventHub",
    "INDEX_FORMAT",
    "KEY_PATTERN",
    "LiveError",
    "LiveServer",
    "LiveSession",
    "MANIFEST_FORMAT",
    "MAX_BODY",
    "NO_STORE_HEADERS",
    "PROTOCOL",
    "SESSION_PATTERN",
    "add_commands",
    "execute",
]
