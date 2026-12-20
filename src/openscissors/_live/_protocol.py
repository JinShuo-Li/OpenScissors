"""Protocol constants, errors, event hub, and loopback/query helpers."""

import hashlib
import ipaddress
import json
import re
import threading
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ..model import Project
from ..timing import FrameRange

INDEX_FORMAT = "openscissors.live.index/1"


MANIFEST_FORMAT = "openscissors.live.manifest/1"


EVENT_FORMAT = "openscissors.live.event/1"


PROTOCOL = "openscissors.live/1"


MAX_BODY = 1_048_576


KEY_PATTERN = re.compile(r"^[0-9a-f]{24}$")


SESSION_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}


class LiveError(ValueError):
    """Protocol error with an HTTP status, stable code and details."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details or {}

    def payload(self) -> dict:
        error = {"code": self.code, "message": str(self)}
        if self.details:
            error["details"] = self.details
        return {"ok": False, "error": error}


def _copy(data):
    return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _project_digest(project: Project) -> str:
    return hashlib.sha256(project.model_dump_json().encode()).hexdigest()


def _resolve_under(root: Path, relative: str | Path) -> Path:
    root = root.resolve()
    candidate = Path(relative)
    if candidate.is_absolute():
        raise LiveError(400, "path_escape", "Absolute paths are not allowed")
    raw = str(candidate)
    if "\x00" in raw or "\\" in raw:
        raise LiveError(400, "path_escape", "Invalid path characters")
    if any(part in ("", "..") for part in candidate.parts):
        if raw not in (".", ""):
            raise LiveError(400, "path_escape", "Parent path traversal is not allowed")
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise LiveError(403, "path_escape", "Path escapes the project root")
    return resolved


def _json_range(window: FrameRange) -> dict:
    return {"start": window.start, "end": window.end, "length": window.length}


def _sequence_slug(name: str) -> str:
    return _sha256_text(name)[:12]


class EventHub:
    """Bounded in-memory SSE event hub with monotonic sequence numbers."""

    def __init__(self, session_id: str, limit: int = 256):
        self.session_id = session_id
        self._condition = threading.Condition(threading.RLock())
        self._events: deque[dict] = deque(maxlen=limit)
        self._seq = 0
        self._closed = False

    @property
    def last_seq(self) -> int:
        with self._condition:
            return self._seq

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def publish(self, kind: str, *, revision: int | None = None, **fields) -> dict | None:
        with self._condition:
            if self._closed:
                return None
            self._seq += 1
            event = {
                "format": EVENT_FORMAT,
                "seq": self._seq,
                "kind": kind,
                "session_id": self.session_id,
                "revision": revision,
                "data": _copy(fields),
            }
            self._events.append(event)
            self._condition.notify_all()
            return _copy(event)

    def history(
        self,
        after_seq: int = 0,
        kinds: set[str] | None = None,
    ) -> list[dict]:
        with self._condition:
            selected = [
                event for event in self._events if event["seq"] > after_seq
            ]
            if kinds is not None:
                selected = [
                    event for event in selected if event["kind"] in kinds
                ]
            return [_copy(event) for event in selected]

    def wait(
        self, after_seq: int, timeout: float = 0.25
    ) -> tuple[list[dict], bool]:
        with self._condition:
            pending = [
                event for event in self._events if event["seq"] > after_seq
            ]
            if pending or self._closed:
                return [_copy(event) for event in pending], self._closed
            self._condition.wait(timeout)
            pending = [
                event for event in self._events if event["seq"] > after_seq
            ]
            return [_copy(event) for event in pending], self._closed

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()


def _collab_http_status(result: dict) -> int:
    if result.get("ok"):
        return 200
    code = (result.get("error") or {}).get("code")
    if code == "invalid_request":
        return 400
    if code in {
        "revision_conflict",
        "lock_conflict",
        "ownership_conflict",
        "session_closed",
    }:
        return 409
    return 400


def _collab_handle_broker(broker, request: dict) -> dict:
    try:
        result = broker.handle(request)
    except ValueError as exc:
        return {
            "ok": False,
            "error": {"code": "invalid_request", "message": str(exc)},
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": {"code": "io_error", "message": str(exc)},
        }
    if not isinstance(result, dict):
        return {
            "ok": False,
            "error": {
                "code": "invalid_response",
                "message": "Collaboration broker returned a non-object response",
            },
        }
    return result


def _loopback_host(host: str) -> str:
    if not isinstance(host, str) or not host:
        raise ValueError("Live preview host must be an explicit loopback address")
    if host == "localhost":
        return "127.0.0.1"
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "Live preview host must be 127.0.0.1, ::1 or localhost"
        ) from exc
    if not parsed.is_loopback:
        raise ValueError("Live preview server binds to loopback addresses only")
    return str(parsed)


def _host_header_is_loopback(host: str | None) -> bool:
    if not host or any(
        character in host for character in "@/\\?# \t\r\n"
    ):
        return False
    try:
        parsed = urlsplit("//" + host)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    if not hostname:
        return False
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _parse_query(raw: str) -> dict[str, str]:
    try:
        parsed = parse_qs(raw, keep_blank_values=True, strict_parsing=False)
    except ValueError as exc:
        raise LiveError(400, "invalid_query", str(exc)) from exc
    result = {}
    for key, values in parsed.items():
        if len(values) != 1:
            raise LiveError(
                400, "invalid_query", f"Duplicate query parameter: {key}"
            )
        result[key] = values[0]
    return result


def _require_query(query: dict[str, str], allowed: set[str]):
    unknown = set(query) - allowed
    if unknown:
        raise LiveError(
            400,
            "invalid_query",
            "Unknown query parameter(s): " + ", ".join(sorted(unknown)),
        )


def _query_int(query: dict[str, str], name: str) -> int | None:
    if name not in query:
        return None
    value = query[name]
    if not re.fullmatch(r"-?\d+", value):
        raise LiveError(
            400, "invalid_query", f"Query parameter {name} must be an integer"
        )
    return int(value)


def _body_int(data: dict, name: str) -> int | None:
    if name not in data or data[name] is None:
        return None
    value = data[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise LiveError(
            400, "invalid_request", f"{name} must be an integer frame"
        )
    return value


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for part in header.split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.startswith('"') and token.endswith('"') and len(token) >= 2:
            token = token[1:-1]
        if token == etag:
            return True
    return False


_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenScissors Live Preview</title>
<style>
body { font-family: system-ui, sans-serif; margin: 1.5rem; background: #111; color: #eee; }
main { max-width: 980px; margin: auto; }
.row { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; margin: .5rem 0; }
input, button { padding: .35rem .5rem; background: #222; color: #eee; border: 1px solid #555; }
button { cursor: pointer; }
video, img { max-width: 100%; background: #000; border: 1px solid #333; }
#status { white-space: pre-wrap; font-family: monospace; color: #9cf; }
#log { white-space: pre-wrap; font-family: monospace; font-size: .8rem; max-height: 12rem; overflow: auto; background: #181818; padding: .5rem; }
</style>
</head>
<body>
<main>
<h1>OpenScissors Live Preview</h1>
<div id="status">loading...</div>
<div class="row">
  <label>Start <input id="start" type="number" min="0" value="0"></label>
  <label>End <input id="end" type="number" min="1"></label>
  <button id="manifest">Load range</button>
  <button id="render">Render range</button>
</div>
<div class="row">
  <button id="prev">Step -1</button>
  <button id="next">Step +1</button>
  <label>Frame <input id="frame" type="number" min="0" value="0"></label>
  <button id="show-frame">Show frame</button>
  <button id="show-thumb">Show thumbnail</button>
  <label><input id="loop" type="checkbox" checked> Loop</label>
</div>
<video id="media" controls preload="metadata"></video>
<div><img id="thumb" alt="frame preview" hidden></div>
<h3>Events</h3>
<div id="log"></div>
</main>
<script>
const $ = id => document.getElementById(id);
let manifest = null;
function status(text) { $('status').textContent = text; }
async function json(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error((data.error && data.error.message) || response.statusText);
  return data;
}
async function loadManifest() {
  const p = new URLSearchParams();
  if ($('start').value !== '') p.set('start', $('start').value);
  if ($('end').value !== '') p.set('end', $('end').value);
  manifest = await json('/api/manifest?' + p.toString());
  status(JSON.stringify({revision: manifest.revision, window: manifest.window,
    preview: manifest.preview.ready, cache: manifest.cache.stats}, null, 2));
  $('end').value = manifest.window.end;
  $('frame').max = manifest.window.end - 1;
  if (manifest.preview.ready) $('media').src = manifest.preview.media_url + '&t=' + Date.now();
  return manifest;
}
$('manifest').onclick = () => loadManifest().catch(error => status(String(error)));
$('render').onclick = async () => {
  try {
    const body = {start: Number($('start').value), end: Number($('end').value)};
    const preview = await json('/api/render', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    status(JSON.stringify(preview, null, 2));
    await loadManifest();
  } catch (error) { status(String(error)); }
};
$('show-frame').onclick = () => {
  const frame = Number($('frame').value);
  $('thumb').hidden = false;
  $('thumb').src = '/api/frame/' + frame + '?t=' + Date.now();
};
$('show-thumb').onclick = () => {
  const frame = Number($('frame').value);
  $('thumb').hidden = false;
  $('thumb').src = '/api/thumbnail/' + frame + '?w=480&t=' + Date.now();
};
$('prev').onclick = () => { $('frame').value = Math.max(0, Number($('frame').value) - 1); $('show-frame').click(); };
$('next').onclick = () => { $('frame').value = Number($('frame').value) + 1; $('show-frame').click(); };
const events = new EventSource('/api/events?since=0');
for (const kind of ['hello', 'revision', 'render', 'progress']) {
  events.addEventListener(kind, event => {
    $('log').textContent = kind + ' ' + event.data + '\\n' + $('log').textContent.slice(0, 4000);
    if (kind === 'revision') loadManifest().catch(error => status(String(error)));
  });
}
loadManifest().catch(error => status(String(error)));
</script>
</body>
</html>
"""

