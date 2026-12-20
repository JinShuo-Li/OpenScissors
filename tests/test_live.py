import argparse
import io
import json
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from openscissors import (
    Asset,
    Clip,
    FrameRange,
    Project,
    Sequence,
    Track,
)
from openscissors.collab import CollabBroker, CollabSession
from openscissors.edit import AddTrack, Place, Register, Visual, apply
from openscissors.effects import Picture
from openscissors.live import LiveServer, add_commands
from openscissors.media import probe
from openscissors.plan import plan
from openscissors.store import Store

HAS_FFMPEG = all(shutil.which(item) for item in ("ffmpeg", "ffprobe"))
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ffmpeg(*args):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)]
    )


@pytest.fixture
def media_store(tmp_path):
    if not HAS_FFMPEG:
        pytest.skip("FFmpeg tools required")
    project = Project(
        sequences=[Sequence(id="main", width=64, height=48, fps=24)]
    )
    for name, frequency in (("red", 440), ("blue", 880)):
        path = tmp_path / f"{name}.mkv"
        _ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={name}:s=64x48:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate=48000:duration=2",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            path,
        )
        project = apply(project, Register(asset=probe(name, path)))
    project = apply(
        project,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(
            track="V1",
            clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 24}},
        ),
        Place(
            track="V1",
            clip={"id": "blue", "asset": "blue", "span": {"start": 24, "end": 48}},
        ),
        Place(
            track="A1",
            clip={"id": "voice", "asset": "red", "span": {"start": 0, "end": 48}},
        ),
    )
    store = Store(tmp_path / "project.osc.json")
    store.create(project)
    return store


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode("utf8"))

    @property
    def text(self):
        return self.body.decode("utf8")


class HttpClient:
    def __init__(self, base_url):
        self.base_url = base_url

    def request(
        self,
        path,
        method="GET",
        body=None,
        headers=None,
        timeout=30,
    ):
        header_map = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                data = bytes(body)
            elif isinstance(body, str):
                data = body.encode()
            else:
                data = json.dumps(body).encode()
                header_map.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers=header_map,
        )
        try:
            with LOCAL_OPENER.open(request, timeout=timeout) as response:
                return Response(response.status, response.headers, response.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, exc.headers, exc.read())


class SseReader:
    def __init__(self, url, *, match=None, headers=None, timeout=10):
        self.url = url
        self.match = match
        self.headers = headers or {}
        self.timeout = timeout
        self.events = []
        self.error = None
        self.matched = False
        self.connected = threading.Event()
        self.hello = threading.Event()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def join(self, timeout=5):
        self.thread.join(timeout=timeout)
        return not self.thread.is_alive()

    def _run(self):
        try:
            request = urllib.request.Request(
                self.url,
                headers={"Accept": "text/event-stream", **self.headers},
            )
            with LOCAL_OPENER.open(request, timeout=self.timeout) as response:
                self.connected.set()
                event = None
                data_lines = []
                for raw in response:
                    line = raw.decode("utf8").rstrip("\r\n")
                    if not line:
                        if data_lines:
                            payload = json.loads("\n".join(data_lines))
                            self.events.append((event, payload))
                            if event == "hello":
                                self.hello.set()
                            if self.match is not None and self.match(event, payload):
                                self.matched = True
                                break
                        event = None
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
        except Exception as exc:  # noqa: BLE001 - recorded for assertions
            self.error = exc
        finally:
            self.connected.set()
            self.hello.set()
            self.done.set()


def _raw_exchange(port, raw_request: bytes) -> tuple[int, bytes, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw_request)
        chunks = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.splitlines()[0].decode("ascii")
    return int(status_line.split()[1]), head, body


def _ffprobe_video(path: Path) -> dict:
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=width,height,nb_read_frames,r_frame_rate",
            "-of",
            "json",
            str(path),
        ]
    )
    return json.loads(raw)["streams"][0]


def _picture_op(scale: float = 0.5) -> dict:
    return {
        "op": "picture",
        "clip_id": "base",
        "track": "V1",
        "settings": {"scale": scale},
    }


def test_live_index_manifest_range_render_media_frames_and_cache(media_store, tmp_path):
    server = LiveServer(media_store, poll_interval=0.05)
    server.start()
    try:
        client = HttpClient(server.url)
        pages = client.request("/")
        assert pages.status == 200
        assert "text/html" in pages.headers["Content-Type"]
        assert "OpenScissors Live Preview" in pages.text
        assert pages.headers["X-Content-Type-Options"] == "nosniff"
        assert "default-src 'self'" in pages.headers["Content-Security-Policy"]
        assert pages.headers["Cache-Control"] == "no-store"

        index = client.request("/api/index")
        assert index.status == 200
        index_data = index.json()
        project = media_store.load()
        revision = project.revision
        assert index_data["format"] == "openscissors.live.index/1"
        assert index_data["revision"] == revision
        assert index_data["loopback_only"] is True
        assert index_data["editing_required"] is False
        assert index_data["mcp_listener_added"] is False
        assert index_data["capabilities"]["preview"] is True
        assert index_data["capabilities"]["editing_independent"] is True
        assert index_data["capabilities"]["collaboration"] is False
        assert index_data["endpoints"]["events"] == "/api/events"

        full_manifest_response = client.request("/api/manifest")
        assert full_manifest_response.status == 200
        manifest = full_manifest_response.json()
        sequence = project.sequence("main")
        full_window = FrameRange(start=0, end=48)
        expected_full = plan(sequence, full_window)
        assert manifest["format"] == "openscissors.live.manifest/1"
        assert manifest["revision"] == revision
        assert manifest["window"] == {"start": 0, "end": 48, "length": 48}
        assert manifest["plan"] == expected_full.model_dump(mode="json")
        assert manifest["playback"]["loop"] is True
        assert manifest["playback"]["step"] == 1
        assert manifest["playback"]["mode"] == "full"
        assert manifest["playback"]["frame_duration_seconds"] == pytest.approx(
            1 / 24
        )
        assert manifest["preview"]["ready"] is False
        assert len(manifest["preview"]["cache_key"]) == 24
        assert manifest["preview"]["render_request"] == {
            "sequence": "main",
            "start": 0,
            "end": 48,
        }
        assert manifest["managed_color"]["policy"] == "explicit-only"
        assert manifest["managed_color"]["automatic_transform"] is False

        not_ready = client.request("/api/media?sequence=main&start=0&end=12")
        assert not_ready.status == 404
        not_ready_data = not_ready.json()
        assert not_ready_data["error"]["code"] == "render_required"
        assert not_ready_data["error"]["details"]["render_url"] == "/api/render"
        assert not_ready_data["error"]["details"]["stale"] is False
        assert not_ready_data["error"]["details"]["window"]["length"] == 12

        rendered_response = client.request(
            "/api/render",
            method="POST",
            body={"sequence": "main", "start": 0, "end": 12},
        )
        assert rendered_response.status == 200
        rendered = rendered_response.json()
        assert rendered["ready"] is True
        assert rendered["reused"] is False
        assert rendered["revision"] == revision
        assert rendered["window"] == {"start": 0, "end": 12, "length": 12}
        assert rendered["width"] == 64
        assert rendered["height"] == 48
        assert rendered["bytes"] > 0
        assert rendered["renderer"]["misses"] >= 1
        range_key = rendered["cache_key"]

        media_response = client.request(rendered["media_url"])
        assert media_response.status == 200
        assert media_response.headers["Content-Type"] == "video/mp4"
        assert media_response.headers["Accept-Ranges"] == "bytes"
        assert len(media_response.body) == rendered["bytes"]
        media_path = tmp_path / "preview-range.mp4"
        media_path.write_bytes(media_response.body)
        stream = _ffprobe_video(media_path)
        assert int(stream["width"]) == 64
        assert int(stream["height"]) == 48
        assert int(stream["nb_read_frames"]) == 12
        assert stream["r_frame_rate"] == "24/1"

        ranged_manifest = client.request("/api/manifest?start=0&end=12")
        ranged_data = ranged_manifest.json()
        expected_range = plan(sequence, FrameRange(start=0, end=12))
        assert ranged_data["plan"] == expected_range.model_dump(mode="json")
        assert ranged_data["window"] == {"start": 0, "end": 12, "length": 12}
        assert ranged_data["playback"]["mode"] == "range"
        assert ranged_data["preview"]["ready"] is True
        assert ranged_data["preview"]["cache_key"] == range_key
        assert ranged_data["preview"]["reused"] is False
        assert ranged_data["cache"]["stats"]["preview_cache"] == {
            "hits": 0,
            "misses": 1,
        }

        reused_response = client.request(
            "/api/render", method="POST", body={"start": 0, "end": 12}
        )
        assert reused_response.status == 200
        reused = reused_response.json()
        assert reused["reused"] is True
        assert reused["cache_key"] == range_key
        index_after = client.request("/api/index").json()
        assert index_after["cache"]["stats"]["preview_cache"] == {
            "hits": 1,
            "misses": 1,
        }
        ranged_after = client.request("/api/manifest?start=0&end=12").json()
        assert ranged_after["preview"]["reused"] is True
        assert ranged_after["cache"]["stats"]["preview_cache"]["hits"] == 1

        other_manifest = client.request("/api/manifest?start=24&end=36").json()
        assert other_manifest["window"] == {"start": 24, "end": 36, "length": 36 - 24}
        assert other_manifest["preview"]["ready"] is False
        assert other_manifest["preview"]["cache_key"] != range_key
        other = client.request(
            "/api/render", method="POST", body={"start": 24, "end": 36}
        ).json()
        assert other["ready"] is True
        assert other["reused"] is False
        other_media = client.request(other["media_url"])
        assert other_media.status == 200
        other_path = tmp_path / "preview-other.mp4"
        other_path.write_bytes(other_media.body)
        other_stream = _ffprobe_video(other_path)
        assert int(other_stream["nb_read_frames"]) == 12
        other_plan = plan(sequence, FrameRange(start=24, end=36))
        assert other["window"] == {"start": 24, "end": 36, "length": 12}
        assert other_plan.window == FrameRange(start=24, end=36)

        total = len(media_response.body)
        etag = media_response.headers["ETag"]
        not_modified = client.request(
            rendered["media_url"], headers={"If-None-Match": etag}
        )
        assert not_modified.status == 304
        assert not_modified.body == b""
        partial = client.request(
            rendered["media_url"], headers={"Range": "bytes=0-99"}
        )
        assert partial.status == 206
        assert len(partial.body) == 100
        assert partial.headers["Content-Range"] == f"bytes 0-99/{total}"
        assert partial.body == media_response.body[:100]
        suffix = client.request(
            rendered["media_url"], headers={"Range": "bytes=-64"}
        )
        assert suffix.status == 206
        assert suffix.headers["Content-Range"] == (
            f"bytes {total - 64}-{total - 1}/{total}"
        )
        assert suffix.body == media_response.body[-64:]
        head = client.request(rendered["media_url"], method="HEAD")
        assert head.status == 200
        assert head.body == b""
        assert int(head.headers["Content-Length"]) == total
        unsatisfiable = client.request(
            rendered["media_url"], headers={"Range": "bytes=999999-"}
        )
        assert unsatisfiable.status == 416
        assert unsatisfiable.headers["Content-Range"] == f"bytes */{total}"
        assert unsatisfiable.json()["error"]["code"] == "invalid_range"
        malformed_range = client.request(
            rendered["media_url"], headers={"Range": "bytes=abc"}
        )
        assert malformed_range.status == 416
        if_range_mismatch = client.request(
            rendered["media_url"],
            headers={"Range": "bytes=0-9", "If-Range": '"stale"'},
        )
        assert if_range_mismatch.status == 200
        assert len(if_range_mismatch.body) == total
        current_range = client.request("/api/media?start=0&end=12")
        assert current_range.status == 200
        assert len(current_range.body) == total

        frame_response = client.request("/api/frame/0")
        assert frame_response.status == 200
        assert frame_response.headers["Content-Type"] == "image/png"
        image = Image.open(io.BytesIO(frame_response.body))
        assert image.size == (64, 48)
        assert image.mode == "RGB"
        frame_etag = frame_response.headers["ETag"]
        assert frame_etag
        frame_repeat = client.request("/api/frame/0")
        assert frame_repeat.status == 200
        assert frame_repeat.headers["ETag"] == frame_etag
        assert frame_repeat.body == frame_response.body
        frame_304 = client.request(
            "/api/frame/0", headers={"If-None-Match": frame_etag}
        )
        assert frame_304.status == 304
        assert frame_304.body == b""

        thumb_response = client.request("/api/thumbnail/0?w=32")
        assert thumb_response.status == 200
        assert thumb_response.headers["Content-Type"] == "image/png"
        thumb = Image.open(io.BytesIO(thumb_response.body))
        assert thumb.size == (32, 24)
        thumb_etag = thumb_response.headers["ETag"]
        thumb_repeat = client.request("/api/thumbnail/0?w=32")
        assert thumb_repeat.status == 200
        assert thumb_repeat.headers["ETag"] == thumb_etag
        assert thumb_repeat.body == thumb_response.body
        thumb_304 = client.request(
            "/api/thumbnail/0?w=32", headers={"If-None-Match": thumb_etag}
        )
        assert thumb_304.status == 304

        stats = client.request("/api/index").json()["cache"]["stats"]
        assert stats["frame_cache"]["hits"] >= 1
        assert stats["frame_cache"]["misses"] >= 1
        assert stats["thumbnail_cache"]["hits"] >= 1
        assert stats["thumbnail_cache"]["misses"] >= 1
        assert stats["preview_cache"] == {"hits": 1, "misses": 2}
        assert stats["renderer_cache"]["misses"] >= 1

        # Range plans are also directly visible in the rendered media payload.
        assert (
            plan(sequence, FrameRange(start=0, end=12)).model_dump(mode="json")
            == expected_range.model_dump(mode="json")
        )
    finally:
        server.stop()
    assert server.stopped


def test_live_hot_reload_sse_progress_and_stale_preview_invalidation(
    media_store, tmp_path
):
    server = LiveServer(media_store, poll_interval=0.05)
    server.start()
    try:
        client = HttpClient(server.url)
        first_render = client.request(
            "/api/render", method="POST", body={"start": 0, "end": 12}
        ).json()
        assert first_render["ready"] is True
        frame_before = client.request("/api/frame/0")
        assert frame_before.status == 200
        old_key = first_render["cache_key"]
        old_revision = media_store.load().revision

        revision_sse = SseReader(
            server.url + "/api/events",
            match=lambda event, payload: event == "revision",
        ).start()
        assert revision_sse.hello.wait(4)
        updated = media_store.commit(
            Visual(
                sequence="main",
                track="V1",
                clip_id="base",
                settings=Picture(scale=0.5),
            ),
            expected=old_revision,
        )
        assert updated.revision == old_revision + 1
        assert revision_sse.done.wait(5)
        assert revision_sse.error is None
        assert revision_sse.matched is True
        revision_events = [
            payload
            for event, payload in revision_sse.events
            if event == "revision"
        ]
        assert revision_events
        event = revision_events[-1]
        assert event["kind"] == "revision"
        assert event["revision"] == updated.revision
        assert event["data"]["previous_revision"] == old_revision
        assert event["data"]["changed"] is True
        assert event["data"]["digest"]
        assert event["data"]["previous_digest"]

        manifest = client.request("/api/manifest?start=0&end=12").json()
        assert manifest["revision"] == updated.revision
        assert manifest["preview"]["ready"] is False
        assert manifest["preview"]["cache_key"] != old_key
        stale_media = client.request("/api/media?start=0&end=12")
        assert stale_media.status == 404
        assert stale_media.json()["error"]["code"] == "render_required"
        assert stale_media.json()["error"]["details"]["stale"] is True
        pinned = client.request(first_render["media_url"])
        assert pinned.status == 200

        frame_after = client.request("/api/frame/0")
        assert frame_after.status == 200
        assert frame_after.headers["ETag"] != frame_before.headers["ETag"]
        assert frame_after.body != frame_before.body

        progress_sse = SseReader(
            server.url + "/api/events",
            match=lambda event, payload: event == "render",
        ).start()
        assert progress_sse.hello.wait(4)
        fresh = client.request(
            "/api/render", method="POST", body={"start": 0, "end": 12}
        ).json()
        assert fresh["ready"] is True
        assert fresh["reused"] is False
        assert fresh["revision"] == updated.revision
        assert progress_sse.done.wait(5)
        assert progress_sse.error is None
        assert progress_sse.matched is True
        kinds = [event for event, _ in progress_sse.events]
        assert "progress" in kinds
        assert "render" in kinds
        progress_payloads = [
            payload
            for event, payload in progress_sse.events
            if event == "progress"
        ]
        assert any(
            payload["data"].get("phase") == "complete"
            and payload["data"].get("rendered") == 12
            and payload["data"].get("total") == 12
            for payload in progress_payloads
        )
        render_event = [
            payload
            for event, payload in progress_sse.events
            if event == "render"
        ][-1]
        assert render_event["data"]["cache_key"] == fresh["cache_key"]
        assert render_event["data"]["reused"] is False
        assert render_event["revision"] == updated.revision
        assert fresh["cache_key"] != old_key

        cached = client.request(
            "/api/render", method="POST", body={"start": 0, "end": 12}
        ).json()
        assert cached["reused"] is True
        stats = client.request("/api/index").json()["cache"]["stats"]
        assert stats["preview_cache"]["hits"] >= 1
        assert stats["preview_cache"]["misses"] >= 2
    finally:
        server.stop()


def test_live_security_guards_errors_port_binding_and_clean_shutdown(media_store):
    with pytest.raises(ValueError):
        LiveServer(media_store, host="0.0.0.0")
    with pytest.raises(ValueError):
        LiveServer(media_store, host="example.com")
    with pytest.raises(ValueError):
        LiveServer(media_store, host="")
    with pytest.raises(ValueError):
        LiveServer(media_store, port=-1)
    with pytest.raises(ValueError):
        LiveServer(media_store, poll_interval=0)
    with pytest.raises(ValueError):
        LiveServer(media_store, sse_heartbeat=0)

    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupied.bind(("127.0.0.1", 0))
    occupied.listen(1)
    occupied_port = occupied.getsockname()[1]
    blocked = LiveServer(media_store, port=occupied_port, poll_interval=0.05)
    with pytest.raises(OSError):
        blocked.start()
    occupied.close()

    server = LiveServer(media_store, poll_interval=0.05, sse_heartbeat=0.1)
    server.start()
    port = server.port
    assert port and port > 0
    assert server.url == f"http://127.0.0.1:{port}"
    client = HttpClient(server.url)
    try:
        status, head, body = _raw_exchange(
            port,
            (
                b"GET /api/index HTTP/1.0\r\n"
                b"Host: evil.example\r\n\r\n"
            ),
        )
        assert status == 403
        assert json.loads(body)["error"]["code"] == "invalid_host"
        status, _, body = _raw_exchange(
            port, b"GET /api/index HTTP/1.0\r\n\r\n"
        )
        assert status == 403
        status, _, body = _raw_exchange(
            port,
            (
                "GET /api/index HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{port}\r\n\r\n"
            ).encode(),
        )
        assert status == 200
        assert json.loads(body)["revision"] == media_store.load().revision
        status, _, body = _raw_exchange(
            port,
            (
                "GET /api/%2e%2e/index HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{port}\r\n\r\n"
            ).encode(),
        )
        assert status == 400
        assert json.loads(body)["error"]["code"] == "path_escape"
        status, _, body = _raw_exchange(
            port,
            (
                "GET /api/manifest?path=secret HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{port}\r\n\r\n"
            ).encode(),
        )
        assert status == 400
        assert json.loads(body)["error"]["code"] == "invalid_query"
        status, _, body = _raw_exchange(
            port,
            (
                "POST /api/render HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: 2000000\r\n\r\n"
            ).encode(),
        )
        assert status == 413
        assert json.loads(body)["error"]["code"] == "payload_too_large"

        invalid_range = client.request("/api/manifest?start=5&end=5")
        assert invalid_range.status == 400
        assert invalid_range.json()["error"]["code"] == "invalid_range"
        assert client.request("/api/manifest?start=0&end=999").status == 400
        assert client.request("/api/manifest?start=-1&end=5").status == 400
        assert client.request("/api/manifest?start=abc&end=5").status == 400
        unknown_sequence = client.request("/api/manifest?sequence=nope")
        assert unknown_sequence.status == 404
        assert unknown_sequence.json()["error"]["code"] == "unknown_sequence"
        assert client.request("/api/media?file=x").status == 400
        assert client.request("/api/nope").status == 404
        assert client.request("/api/index", method="POST", body={}).status == 405
        assert client.request("/api/render").status == 405
        assert client.request("/api/frame/48").status == 400
        assert client.request("/api/frame/-1").status == 404
        assert client.request("/api/frame/abc").status == 404
        assert client.request("/api/thumbnail/0?w=0").status == 400
        assert client.request("/api/thumbnail/0?w=abc").status == 400
        bad_json = client.request(
            "/api/render",
            method="POST",
            body=b"{bad",
            headers={"Content-Type": "application/json"},
        )
        assert bad_json.status == 400
        assert bad_json.json()["error"]["code"] == "invalid_json"
        array_json = client.request(
            "/api/render",
            method="POST",
            body=b"[]",
            headers={"Content-Type": "application/json"},
        )
        assert array_json.status == 400
        media_type = client.request(
            "/api/render",
            method="POST",
            body=b"{}",
            headers={"Content-Type": "text/plain"},
        )
        assert media_type.status == 415
        unknown_field = client.request(
            "/api/render",
            method="POST",
            body={"start": 0, "end": 12, "bogus": True},
        )
        assert unknown_field.status == 400
        disabled = client.request("/api/collab/state")
        assert disabled.status == 404
        assert disabled.json()["error"]["code"] == "collaboration_disabled"
        disabled_post = client.request(
            "/api/collab", method="POST", body={"action": "snapshot"}
        )
        assert disabled_post.status == 404

        streaming = SseReader(server.url + "/api/events").start()
        assert streaming.hello.wait(4)
        started = time.monotonic()
        server.stop()
        assert server.stopped
        assert streaming.done.wait(3)
        assert time.monotonic() - started < 3
        assert streaming.error is None
        assert any(event == "shutdown" for event, _ in streaming.events)
        with pytest.raises((urllib.error.URLError, OSError)):
            LOCAL_OPENER.open(server.url + "/api/index", timeout=2)
        with pytest.raises(RuntimeError):
            server.start()

        rebound = LiveServer(media_store, port=port, poll_interval=0.05)
        rebound.start()
        try:
            assert rebound.url == server.url
            assert HttpClient(rebound.url).request("/api/index").status == 200
        finally:
            rebound.stop()
    finally:
        server.stop()


def test_live_collaboration_http_and_sse_relay(media_store, tmp_path):
    collab_session = CollabSession(
        media_store,
        session_id="live-collab",
        log_path=tmp_path / "collab.jsonl",
        root=tmp_path,
    )
    broker = CollabBroker(collab_session)
    server = LiveServer(
        media_store, poll_interval=0.05, collab_broker=broker
    )
    server.start()
    try:
        client = HttpClient(server.url)
        index = client.request("/api/index").json()
        assert index["capabilities"]["collaboration"] is True
        assert index["endpoints"]["collaboration_state"] == "/api/collab/state"
        assert index["collaboration"]["enabled"] is True
        state = client.request("/api/collab/state")
        assert state.status == 200
        assert state.json()["ok"] is True
        assert state.json()["format"] == "openscissors.collab.snapshot/1"
        joined = client.request(
            "/api/collab",
            method="POST",
            body={"action": "join", "client_id": "a", "user": "Alice"},
        )
        assert joined.status == 200
        assert joined.json()["client_id"] == "a"
        assert client.request(
            "/api/collab",
            method="POST",
            body={"action": "join", "client_id": "b", "user": "Bob"},
        ).status == 200

        events = SseReader(
            server.url + "/api/collab/events",
            match=lambda event, payload: (
                event == "collab"
                and payload.get("data", {}).get("action") == "operation_applied"
            ),
        ).start()
        assert events.hello.wait(4)
        revision_before = media_store.load().revision
        submitted = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "a",
                "expected_revision": revision_before,
                "operations": [_picture_op(0.5)],
            },
        )
        assert submitted.status == 200
        submitted_data = submitted.json()
        assert submitted_data["status"] == "applied"
        assert submitted_data["revision"] == revision_before + 1
        assert events.done.wait(5)
        assert events.error is None
        assert events.matched is True
        collab_payload = [
            payload for event, payload in events.events if event == "collab"
        ][-1]
        assert collab_payload["kind"] == "collab"
        assert collab_payload["data"]["action"] == "operation_applied"
        assert collab_payload["data"]["event"]["kind"] == "operation_applied"
        assert collab_payload["data"]["event"]["revision"] == (
            revision_before + 1
        )
        refreshed = client.request("/api/index").json()
        assert refreshed["revision"] == revision_before + 1

        revision_after = media_store.load().revision
        locked = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "lock",
                "client_id": "a",
                "track": "V1",
                "span": {"start": 0, "end": 10},
            },
        )
        assert locked.status == 200
        assert locked.json()["lock"]["id"] == "lock-1"
        rejected = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "b",
                "expected_revision": revision_after,
                "operations": [_picture_op(0.25)],
            },
        )
        assert rejected.status == 409
        rejected_data = rejected.json()
        assert rejected_data["ok"] is False
        assert rejected_data["error"]["code"] == "lock_conflict"
        assert media_store.load().revision == revision_after
        assert client.request(
            "/api/collab",
            method="POST",
            body={"action": "unlock", "client_id": "a", "track": "V1"},
        ).status == 200

        conflict_response = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "b",
                "expected_revision": revision_before,
                "operations": [_picture_op(0.75)],
            },
        )
        assert conflict_response.status == 409
        conflict_data = conflict_response.json()
        assert conflict_data["error"]["code"] == "revision_conflict"
        assert conflict_data["conflict"]["status"] == "open"
        resolved = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "resolve",
                "client_id": "b",
                "conflict_id": conflict_data["conflict"]["id"],
                "resolution": "discard",
            },
        )
        assert resolved.status == 200
        assert resolved.json()["status"] == "discarded"
        bad = client.request(
            "/api/collab", method="POST", body={"action": "bogus"}
        )
        assert bad.status == 400
        unknown_client = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "ghost",
                "operations": [_picture_op(0.75)],
            },
        )
        assert unknown_client.status == 400
        assert unknown_client.json()["error"]["code"] == "client_error"
        closed = client.request(
            "/api/collab",
            method="POST",
            body={"action": "close", "client_id": "a"},
        )
        assert closed.status == 200
        after_close = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "a",
                "operations": [_picture_op(0.6)],
            },
        )
        assert after_close.status == 409
        assert after_close.json()["error"]["code"] == "session_closed"
    finally:
        server.stop()


def test_live_default_window_manifest_and_cli_registration(tmp_path):
    clip = Clip(
        id="one",
        asset="cam",
        source_in=1,
        span=FrameRange(start=10, end=40),
    )
    project = Project(
        assets=[
            Asset(
                id="cam",
                duration=8,
                streams=["video", "audio"],
                path="cam.mp4",
            )
        ],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[Track(id="V1", kind="video", clips=[clip])],
            )
        ],
    )
    store = Store(tmp_path / "cut.osc.json")
    store.create(project)
    window = FrameRange(start=10, end=20)
    server = LiveServer(store, default_window=window, poll_interval=0.05)
    server.start()
    try:
        client = HttpClient(server.url)
        manifest = client.request("/api/manifest").json()
        assert manifest["window"] == {"start": 10, "end": 20, "length": 10}
        assert manifest["plan"] == plan(
            project.sequence("main"), window
        ).model_dump(mode="json")
        override = client.request("/api/manifest?start=20&end=30").json()
        assert override["window"] == {"start": 20, "end": 30, "length": 10}
        index = client.request("/api/index").json()
        assert index["default_window"] == {
            "start": 10,
            "end": 20,
            "length": 10,
        }
    finally:
        server.stop()

    parser = argparse.ArgumentParser()
    parser.add_argument("-p", "--project", type=Path, default=Path("cut.osc.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    add_commands(commands)
    args = parser.parse_args(
        [
            "live",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--range",
            "10",
            "20",
            "--sequence",
            "main",
            "--poll-interval",
            "0.05",
        ]
    )
    assert args.command == "live"
    assert args.host == "127.0.0.1"
    assert args.port == 0
    assert args.window == [10, 20]
    assert args.sequence == "main"
    assert args.project == Path("cut.osc.json")
    assert args.poll_interval == 0.05


def test_cli_dispatches_live_command(tmp_path, capsys, monkeypatch):
    from openscissors import cli
    from openscissors import live as live_module

    captured = {}

    def fake_execute(store, args):
        captured["project"] = Path(store.path)
        captured["host"] = args.host
        captured["port"] = args.port
        captured["window"] = args.window
        captured["sequence"] = args.sequence
        captured["poll_interval"] = args.poll_interval
        return {"url": "http://127.0.0.1:0", "stopped": True, "session_id": "s"}

    monkeypatch.setattr(live_module, "execute", fake_execute)
    project = tmp_path / "cut.osc.json"
    code = cli.main(
        [
            "-p",
            str(project),
            "live",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--range",
            "10",
            "20",
            "--sequence",
            "main",
            "--poll-interval",
            "0.05",
        ]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out) == {
        "url": "http://127.0.0.1:0",
        "stopped": True,
        "session_id": "s",
    }
    assert captured == {
        "project": project,
        "host": "127.0.0.1",
        "port": 0,
        "window": [10, 20],
        "sequence": "main",
        "poll_interval": 0.05,
    }
