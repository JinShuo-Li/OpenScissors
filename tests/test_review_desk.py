import io
import json
import re
import shutil
import socket
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from openscissors import FrameRange, Project, Sequence, desk
from openscissors.edit import AddTrack, Place, Register, Visual, apply
from openscissors.effects import Picture
from openscissors.media import probe
from openscissors.store import Store

HAS_FFMPEG = all(shutil.which(item) for item in ("ffmpeg", "ffprobe"))


def _ffmpeg(*args):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)]
    )


@pytest.fixture
def desk_store(tmp_path):
    if not HAS_FFMPEG:
        pytest.skip("FFmpeg tools required")
    project = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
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

    def request(self, path, method="GET", body=None, headers=None, timeout=30):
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
            self.base_url + path, data=data, method=method, headers=header_map
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return Response(response.status, response.headers, response.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, exc.headers, exc.read())


class EventStream:
    """Minimal SSE client that records events and stops after a match."""

    def __init__(self, url, *, match=None, headers=None, timeout=15):
        self.url = url
        self.match = match
        self.headers = headers or {}
        self.timeout = timeout
        self.records = []
        self.hello_payload = None
        self.error = None
        self.matched = False
        self.connected = threading.Event()
        self.hello = threading.Event()
        self.done = threading.Event()
        self._cond = threading.Condition()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def records_for(self, predicate):
        with self._cond:
            return [record for record in self.records if predicate(record)]

    def _run(self):
        event = None
        event_id = None
        data_lines = []

        def commit():
            nonlocal event, event_id, data_lines
            if not data_lines and event is None and event_id is None:
                return False
            raw = "\n".join(data_lines)
            payload = raw
            if raw:
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = raw
            record = {
                "id": event_id,
                "event": event or "message",
                "data": payload,
            }
            with self._cond:
                self.records.append(record)
                self._cond.notify_all()
            if record["event"] == "hello":
                self.hello_payload = payload
                self.hello.set()
            matched = bool(self.match and self.match(record))
            event = None
            event_id = None
            data_lines = []
            if matched:
                self.matched = True
            return matched

        try:
            request = urllib.request.Request(
                self.url,
                headers={"Accept": "text/event-stream", **self.headers},
            )
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                self.connected.set()
                for raw_line in response:
                    line = raw_line.decode("utf8").rstrip("\r\n")
                    if not line:
                        if commit():
                            break
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("id:"):
                        event_id = line[3:].strip()
                    elif line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                else:
                    commit()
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


def _assert_rect(actual, expected, tol=1e-7):
    for field in ("x", "y", "width", "height"):
        assert actual[field] == pytest.approx(expected[field], abs=tol)


def _start_desk(desk_store, **kwargs):
    server = desk.DeskServer(
        desk_store, poll_interval=0.05, sse_heartbeat=0.2, **kwargs
    )
    server.start()
    return server


def test_desk_coordinate_transforms():
    normalized = desk.pixel_to_normalized(
        {"x": 12.8, "y": 9.6, "width": 19.2, "height": 9.6}, 128, 96
    )
    _assert_rect(normalized, {"x": 0.1, "y": 0.1, "width": 0.15, "height": 0.1})
    roundtrip = desk.normalized_to_pixel(normalized, 128, 96)
    _assert_rect(roundtrip, {"x": 12.8, "y": 9.6, "width": 19.2, "height": 9.6})

    proxy = desk.proxy_scale(
        {"x": 64, "y": 36, "width": 128, "height": 72}, (640, 360), (1920, 1080)
    )
    _assert_rect(proxy, {"x": 192, "y": 108, "width": 384, "height": 216})

    crop = desk.map_geometry(
        {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5},
        from_space="source_norm",
        to_space="canvas_norm",
        canvas_size=(200, 100),
        source_size=(200, 100),
        crop=(0.25, 0.25, 0.75, 0.75),
    )
    _assert_rect(crop["rect"], {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})

    point = desk.map_point(
        (0.75, 0.5),
        from_space="source_norm",
        to_space="canvas_norm",
        canvas_size=(100, 100),
        source_size=(100, 100),
        rotation=90,
    )
    assert point[0] == pytest.approx(0.5)
    assert point[1] == pytest.approx(0.25)
    rotated = desk.map_geometry(
        {"x": 0.25, "y": 0.4, "width": 0.5, "height": 0.2},
        from_space="source_norm",
        to_space="canvas_norm",
        canvas_size=(100, 100),
        source_size=(100, 100),
        rotation=90,
    )
    _assert_rect(rotated["rect"], {"x": 0.4, "y": 0.25, "width": 0.2, "height": 0.5})

    scaled = desk.map_geometry(
        {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5},
        from_space="source_norm",
        to_space="canvas_norm",
        canvas_size=(100, 100),
        source_size=(100, 100),
        scale=0.5,
    )
    _assert_rect(
        scaled["rect"], {"x": 0.375, "y": 0.375, "width": 0.25, "height": 0.25}
    )

    window = desk.reframe_window((1920, 1080), (1080, 1920))
    _assert_rect(
        window,
        {"x": 0.341796875, "y": 0.0, "width": 0.31640625, "height": 1.0},
    )
    to_canvas = desk.map_geometry(
        window,
        from_space="source_norm",
        to_space="canvas_norm",
        canvas_size=(1080, 1920),
        source_size=(1920, 1080),
        reframe=window,
    )
    _assert_rect(to_canvas["rect"], {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})
    to_source = desk.map_point(
        (0.25, 0.75),
        from_space="canvas_norm",
        to_space="source_norm",
        canvas_size=(1080, 1920),
        source_size=(1920, 1080),
        reframe=window,
    )
    assert to_source[0] == pytest.approx(window["x"] + 0.25 * window["width"])
    assert to_source[1] == pytest.approx(0.75)
    to_source_px = desk.map_point(
        (0.5, 0.5),
        from_space="canvas_norm",
        to_space="source_px",
        canvas_size=(1080, 1920),
        source_size=(1920, 1080),
        reframe=window,
    )
    assert to_source_px[0] == pytest.approx(960.0)
    assert to_source_px[1] == pytest.approx((window["y"] + 0.5) * 1080)

    with pytest.raises(ValueError):
        desk.pixel_to_normalized({"x": 60, "y": 0, "width": 10, "height": 4}, 64, 48)
    with pytest.raises(ValueError):
        desk.map_point(
            (float("nan"), 0.5),
            from_space="canvas_norm",
            to_space="canvas_norm",
            canvas_size=(64, 48),
        )
    with pytest.raises(ValueError):
        desk.map_point(
            (0.5, 0.5),
            from_space="source_norm",
            to_space="canvas_norm",
            canvas_size=(64, 48),
            source_size=(64, 48),
            scale=-1,
        )
    with pytest.raises(ValueError):
        desk.map_point(
            (0.5, 0.5),
            from_space="canvas_norm",
            to_space="source_norm",
            canvas_size=(64, 48),
            source_size=(64, 48),
            crop=(0.1, 0, 0.9, 1),
            reframe={"x": 0, "y": 0, "width": 0.5, "height": 1},
        )
    with pytest.raises(ValueError):
        desk.map_point(
            (0.5, 0.5),
            from_space="canvas_norm",
            to_space="source_norm",
            canvas_size=(64, 48),
        )
    with pytest.raises(ValueError):
        desk.map_point(
            (0.5, 0.5),
            from_space="unknown",
            to_space="canvas_norm",
            canvas_size=(64, 48),
        )


def test_desk_http_guards_html_and_read_endpoints(desk_store):
    server = _start_desk(desk_store)
    try:
        client = HttpClient(server.url)
        project = desk_store.load()
        revision = project.revision

        page = client.request("/")
        assert page.status == 200
        assert "text/html" in page.headers["Content-Type"]
        assert page.headers["Cache-Control"] == "no-store"
        assert page.headers["X-Content-Type-Options"] == "nosniff"
        csp = page.headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "<script src" not in page.text
        assert "http://" not in page.text and "https://" not in page.text
        assert "OpenScissors" in page.text

        port = server.port
        status, _, body = _raw_exchange(
            port, b"GET /api/desk/state HTTP/1.0\r\nHost: evil.example\r\n\r\n"
        )
        assert status == 403
        assert json.loads(body)["error"]["code"] == "invalid_host"
        status, _, body = _raw_exchange(
            port,
            (
                "GET /api/%2e%2e/desk/state HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{port}\r\n\r\n"
            ).encode(),
        )
        assert status == 400
        assert json.loads(body)["error"]["code"] == "path_escape"

        state_response = client.request("/api/desk/state")
        assert state_response.status == 200
        state = state_response.json()
        assert state["format"] == "openscissors.desk.state/1"
        assert state["protocol"] == "openscissors.desk/1"
        assert state["revision"] == revision
        assert state["sequence"] == "main"
        assert state["duration_frames"] == 48
        assert state["fps"] == 24
        assert state["width"] == 64 and state["height"] == 48
        assert state["capabilities"]["monitor"] is True
        assert state["capabilities"]["filmstrip"] is True
        assert state["capabilities"]["waveform"] is True
        assert state["capabilities"]["tracks"] is True
        assert state["capabilities"]["candidate_wipe"] is True
        assert state["capabilities"]["annotations"] is True
        assert state["capabilities"]["handoff"] is True
        assert state["capabilities"]["sse"] is True
        assert state["capabilities"]["loopback_only"] is True
        assert state["capabilities"]["collaboration"] is False
        assert state["capabilities"]["editing_independent"] is True
        assert state["security"] == {
            "host": "loopback-only",
            "path_scoping": "project-root",
            "annotations": "local-unless-shared",
            "external_assets": False,
        }
        assert state["endpoints"]["timeline"] == "/api/desk/timeline"
        assert state["endpoints"]["events"] == "/api/events"
        assert state["counts"]["annotations"] == 0
        assert state["counts"]["candidates"] == 0

        for path in (
            "/api/desk/state?bogus=1",
            "/api/desk/timeline?sequence=main&sequence=main",
            "/api/desk/selection?frame=0&x=NaN&y=0.5",
            "/api/desk/waveform?sequence=main&start=0&end=24&bins=4",
            "/api/desk/waveform?sequence=main&start=0&end=24&solo=V1",
            "/api/desk/filmstrip?sequence=main&start=0&end=48&count=0",
        ):
            bad = client.request(path)
            assert bad.status == 400, path
            assert bad.json()["error"]["code"] == "invalid_query", path

        timeline = client.request("/api/desk/timeline?sequence=main").json()
        assert timeline["format"] == "openscissors.desk.timeline/1"
        assert timeline["revision"] == revision
        assert timeline["duration_frames"] == 48
        tracks = {track["id"]: track for track in timeline["tracks"]}
        assert set(tracks) == {"V1", "A1"}
        assert [clip["id"] for clip in tracks["V1"]["clips"]] == ["base", "blue"]
        assert tracks["V1"]["clips"][0]["span"] == {
            "start": 0,
            "end": 24,
            "length": 24,
        }
        assert tracks["A1"]["clips"][0]["id"] == "voice"
        assert tracks["V1"]["clips"][0]["picture"]["scale"] == 1.0
        assert tracks["V1"]["clips"][0]["picture"]["key_count"] == 0

        selection = client.request("/api/desk/selection?frame=2&sequence=main").json()
        assert selection["format"] == "openscissors.desk.selection/1"
        assert selection["object"] == {
            "kind": "clip",
            "id": "base",
            "track": "V1",
            "label": "base",
        }
        assert selection["span"] == {"start": 0, "end": 24, "length": 24}
        assert selection["timecode"] == "00:00:00:02"
        assert selection["source_time"]["seconds"] == pytest.approx(2 / 24)
        assert [layer["track"] for layer in selection["layers"]] == ["V1", "A1"]

        hit = client.request(
            "/api/desk/selection?frame=30&sequence=main&x=0.5&y=0.5"
        ).json()
        assert hit["object"]["id"] == "blue"
        audio = client.request(
            "/api/desk/selection?frame=30&sequence=main&track=A1"
        ).json()
        assert audio["object"] == {
            "kind": "clip",
            "id": "voice",
            "track": "A1",
            "label": "voice",
        }
        assert audio["source_time"]["seconds"] == pytest.approx(30 / 24)

        bad_selection = client.request("/api/desk/selection?frame=48")
        assert bad_selection.status == 400
        assert bad_selection.json()["error"]["code"] == "frame_out_of_range"
        bad_point = client.request("/api/desk/selection?frame=0&x=1.5&y=0.5")
        assert bad_point.status == 400
        assert bad_point.json()["error"]["code"] == "invalid_coordinates"
        unknown_track = client.request(
            "/api/desk/selection?frame=0&track=NOPE"
        )
        assert unknown_track.status == 404
        assert unknown_track.json()["error"]["code"] == "unknown_track"

        waveform = client.request(
            "/api/desk/waveform?sequence=main&start=0&end=24&bins=16"
        ).json()
        assert waveform["format"] == "openscissors.desk.waveform/1"
        assert waveform["bins"] == 16
        assert waveform["samples"] == 48000
        assert len(waveform["peak_db"]) == 16
        assert len(waveform["rms_db"]) == 16
        assert waveform["silent"] is False
        assert max(waveform["peak_db"]) > -60

        filmstrip = client.request(
            "/api/desk/filmstrip?sequence=main&start=0&end=48&count=4&width=64"
        ).json()
        assert filmstrip["format"] == "openscissors.desk.filmstrip/1"
        assert [item["frame"] for item in filmstrip["frames"]] == [0, 15, 31, 47]
        assert filmstrip["frames"][0]["thumbnail_url"] == (
            "/api/thumbnail/0?sequence=main&w=64"
        )

        sheet = client.request(
            "/api/desk/filmstrip.png?sequence=main&start=0&end=48"
            "&count=4&width=64&columns=2"
        )
        assert sheet.status == 200
        assert sheet.headers["Content-Type"] == "image/png"
        assert sheet.body.startswith(b"\x89PNG\r\n\x1a\n")
        etag = sheet.headers["ETag"]
        with Image.open(io.BytesIO(sheet.body)) as image:
            assert image.size == (130, 98)
        cached = client.request(
            "/api/desk/filmstrip.png?sequence=main&start=0&end=48"
            "&count=4&width=64&columns=2",
            headers={"If-None-Match": etag},
        )
        assert cached.status == 304
    finally:
        server.stop()


def test_desk_annotations_local_share_reference_and_sse(desk_store):
    server = _start_desk(desk_store)
    try:
        client = HttpClient(server.url)
        revision = desk_store.load().revision
        seq_before = client.request("/api/desk/timeline").json()["event_seq"]

        created = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Label shows at the wrong frame",
                "frame": 2,
                "span": {"start": 0, "end": 24},
                "geometry": {
                    "normalized": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.1}
                },
                "shared": False,
                "client_id": "reviewer-a",
                "expected_revision": revision,
            },
        )
        assert created.status == 200
        data = created.json()
        assert data["ok"] is True
        assert data["event_seq"] == seq_before
        annotation = data["annotation"]
        annotation_id = annotation["id"]
        assert annotation_id.startswith("ann-")
        assert annotation["frame"] == 2
        assert annotation["span"] == {"start": 0, "end": 24, "length": 24}
        assert annotation["timecode"] == "00:00:00:02"
        assert annotation["revision"] == revision
        assert annotation["comment"] == "Label shows at the wrong frame"
        assert annotation["object"] == {
            "kind": "clip",
            "id": "base",
            "track": "V1",
            "label": "base",
        }
        assert annotation["shared"] is False
        assert annotation["client_id"] == "reviewer-a"
        geometry = annotation["geometry"]
        _assert_rect(
            geometry["normalized"],
            {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.1},
        )
        _assert_rect(
            geometry["pixel"],
            {"x": 6.4, "y": 9.6, "width": 19.2, "height": 4.8},
        )
        assert geometry["canvas"] == {"width": 64, "height": 48}
        source = annotation["source"]
        assert source["space"] == "source_norm"
        assert source["asset"] == "red"
        assert source["clip_id"] == "base"
        assert source["width"] == 64 and source["height"] == 48
        assert source["within_source"] is True
        _assert_rect(
            source["normalized"],
            {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.1},
        )
        assert annotation["source_time"]["seconds"] == pytest.approx(2 / 24)
        reference = annotation["reference"]
        assert reference["format"] == "openscissors.desk.reference/1"
        assert reference["id"] == annotation_id
        assert reference["frame"] == 2
        assert reference["timecode"] == "00:00:00:02"
        assert reference["revision"] == revision
        assert reference["object"]["id"] == "base"
        assert reference["geometry"]["normalized"] == geometry["normalized"]

        hidden = client.request(
            "/api/desk/annotations?sequence=main&client_id=reviewer-b"
        ).json()
        assert hidden["count"] == 0
        hidden_get = client.request(
            f"/api/desk/annotations/{annotation_id}?client_id=reviewer-b"
        )
        assert hidden_get.status == 404
        assert hidden_get.json()["error"]["code"] == "annotation_not_found"
        owner = client.request(
            f"/api/desk/annotations/{annotation_id}?client_id=reviewer-a"
        )
        assert owner.status == 200
        visible = client.request("/api/desk/annotations?sequence=main").json()
        assert visible["count"] == 1

        invalid = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Outside",
                "frame": 0,
                "geometry": {
                    "normalized": {"x": 0.9, "y": 0.2, "width": 0.3, "height": 0.2}
                },
            },
        )
        assert invalid.status == 400
        assert invalid.json()["error"]["code"] == "invalid_geometry"
        stale = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Stale",
                "frame": 0,
                "geometry": {
                    "normalized": {"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2}
                },
                "expected_revision": revision - 1,
            },
        )
        assert stale.status == 409
        assert stale.json()["error"]["code"] == "revision_conflict"

        share_stream = EventStream(
            server.url + f"/api/events?since={seq_before}",
            match=lambda record: (
                record["event"] == "annotation"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "updated"
                and record["data"]["data"].get("annotation_id") == annotation_id
            ),
        ).start()
        assert share_stream.hello.wait(5)
        shared = client.request(
            f"/api/desk/annotations/{annotation_id}",
            method="POST",
            body={
                "action": "update",
                "shared": True,
                "expected_revision": revision,
                "client_id": "reviewer-a",
            },
        )
        assert shared.status == 200
        shared_data = shared.json()
        assert shared_data["annotation"]["shared"] is True
        assert shared_data["event_seq"] == seq_before + 1
        assert share_stream.done.wait(5)
        assert share_stream.error is None and share_stream.matched
        event = share_stream.records_for(lambda r: r["event"] == "annotation")[-1]
        assert event["id"] == str(seq_before + 1)
        assert event["data"]["kind"] == "annotation"
        assert event["data"]["data"]["action"] == "updated"
        assert event["data"]["data"]["shared"] is True
        assert event["data"]["data"]["reference"]["id"] == annotation_id
        assert (
            event["data"]["data"]["reference"]["format"]
            == "openscissors.desk.reference/1"
        )

        now_visible = client.request(
            "/api/desk/annotations?sequence=main&client_id=reviewer-b"
        ).json()
        assert now_visible["count"] == 1
        agent_get = client.request(
            f"/api/desk/annotations/{annotation_id}?client_id=reviewer-b"
        )
        assert agent_get.status == 200

        unshare_stream = EventStream(
            server.url + f"/api/events?since={seq_before + 1}",
            match=lambda record: (
                record["event"] == "annotation"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "unshared"
                and record["data"]["data"].get("annotation_id") == annotation_id
            ),
        ).start()
        assert unshare_stream.hello.wait(5)
        unshared = client.request(
            f"/api/desk/annotations/{annotation_id}",
            method="POST",
            body={
                "action": "update",
                "shared": False,
                "client_id": "reviewer-a",
            },
        )
        assert unshared.status == 200
        assert unshared.json()["annotation"]["shared"] is False
        assert unshare_stream.done.wait(5)
        assert unshare_stream.error is None and unshare_stream.matched
        assert client.request(
            f"/api/desk/annotations/{annotation_id}?client_id=reviewer-b"
        ).status == 404

        seq_before_shared = unshared.json()["event_seq"]
        create_stream = EventStream(
            server.url + f"/api/events?since={seq_before_shared}",
            match=lambda record: (
                record["event"] == "annotation"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "created"
            ),
        ).start()
        assert create_stream.hello.wait(5)
        shared_create = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Shared note",
                "frame": 3,
                "geometry": {
                    "normalized": {
                        "x": 0.2,
                        "y": 0.3,
                        "width": 0.2,
                        "height": 0.2,
                    }
                },
                "shared": True,
                "client_id": "reviewer-a",
            },
        )
        assert shared_create.status == 200
        second_id = shared_create.json()["annotation"]["id"]
        assert create_stream.done.wait(5)
        assert create_stream.error is None and create_stream.matched
        created_event = create_stream.records_for(
            lambda r: r["event"] == "annotation"
        )[-1]
        assert created_event["data"]["data"]["annotation"]["id"] == second_id
        assert created_event["data"]["data"]["shared"] is True

        delete_stream = EventStream(
            server.url + f"/api/events?since={shared_create.json()['event_seq']}",
            match=lambda record: (
                record["event"] == "annotation"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "deleted"
                and record["data"]["data"].get("annotation_id") == second_id
            ),
        ).start()
        assert delete_stream.hello.wait(5)
        deleted = client.request(
            f"/api/desk/annotations/{second_id}",
            method="POST",
            body={"action": "delete", "client_id": "reviewer-a"},
        )
        assert deleted.status == 200
        assert deleted.json()["deleted"] == second_id
        assert delete_stream.done.wait(5)
        assert delete_stream.error is None and delete_stream.matched
        assert client.request(
            f"/api/desk/annotations/{second_id}?client_id=reviewer-a"
        ).status == 404
        remaining = client.request("/api/desk/annotations?sequence=main").json()
        assert [item["id"] for item in remaining["annotations"]] == [annotation_id]
    finally:
        server.stop()


def test_desk_annotation_proxy_and_picture_transform_mapping(desk_store):
    server = _start_desk(desk_store)
    try:
        client = HttpClient(server.url)
        revision = desk_store.load().revision
        proxied = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Proxy rectangle",
                "frame": 2,
                "geometry": {
                    "pixel": {"x": 12.8, "y": 9.6, "width": 19.2, "height": 9.6},
                    "proxy": {"width": 128, "height": 96},
                },
            },
        )
        assert proxied.status == 200
        geometry = proxied.json()["annotation"]["geometry"]
        _assert_rect(
            geometry["normalized"],
            {"x": 0.1, "y": 0.1, "width": 0.15, "height": 0.1},
        )
        _assert_rect(
            geometry["pixel"],
            {"x": 6.4, "y": 4.8, "width": 9.6, "height": 4.8},
        )
        assert geometry["proxy"] == {
            "width": 128,
            "height": 96,
            "pixel": {
                "x": 12.8,
                "y": 9.6,
                "width": 19.2,
                "height": 9.6,
            },
        }

        mismatch = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Disagreeing geometry",
                "frame": 2,
                "geometry": {
                    "normalized": {
                        "x": 0.1,
                        "y": 0.1,
                        "width": 0.1,
                        "height": 0.1,
                    },
                    "pixel": {"x": 40.0, "y": 20.0, "width": 20.0, "height": 10.0},
                    "proxy": {"width": 128, "height": 96},
                },
            },
        )
        assert mismatch.status == 400
        assert mismatch.json()["error"]["code"] == "invalid_geometry"

        store = desk_store
        store.commit(
            Visual(
                track="V1",
                clip_id="base",
                settings=Picture(
                    crop=(0.25, 0.25, 0.75, 0.75),
                    rotation=90,
                    scale=0.8,
                    x=0.4,
                    y=0.6,
                ),
            ),
            expected=store.load().revision,
        )
        revision = store.load().revision
        rect = {"x": 0.45, "y": 0.45, "width": 0.2, "height": 0.2}
        transformed = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Transformed source",
                "frame": 0,
                "geometry": {"normalized": rect},
                "expected_revision": revision,
            },
        )
        assert transformed.status == 200
        record = transformed.json()["annotation"]
        expected = desk.map_geometry(
            rect,
            from_space="canvas_norm",
            to_space="source_norm",
            canvas_size=(64, 48),
            source_size=(64, 48),
            crop=(0.25, 0.25, 0.75, 0.75),
            rotation=90,
            scale=0.8,
            fit="contain",
            position=(0.4, 0.6),
        )["rect"]
        source = record["source"]
        _assert_rect(source["normalized"], expected)
        _assert_rect(
            source["pixel"],
            {
                "x": expected["x"] * 64,
                "y": expected["y"] * 48,
                "width": expected["width"] * 64,
                "height": expected["height"] * 48,
            },
        )
        within = (
            expected["x"] >= -1e-6
            and expected["y"] >= -1e-6
            and expected["x"] + expected["width"] <= 1 + 1e-6
            and expected["y"] + expected["height"] <= 1 + 1e-6
        )
        assert source["within_source"] is within
        assert record["transform"]["crop"] == [0.25, 0.25, 0.75, 0.75]
        assert record["transform"]["rotation"] == pytest.approx(90)
        assert record["transform"]["scale"] == pytest.approx(0.8)
        assert record["transform"]["fit"] == "contain"
        assert record["transform"]["x"] == pytest.approx(0.4)
        assert record["transform"]["y"] == pytest.approx(0.6)
        assert record["transform"]["reframe"] is None

        reframed = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Vertical reframe",
                "frame": 2,
                "geometry": {
                    "normalized": {"x": 0.0, "y": 0.0, "width": 0.5, "height": 0.5}
                },
                "transform": {
                    "reframe": {
                        "x": 0.25,
                        "y": 0.0,
                        "width": 0.5,
                        "height": 1.0,
                    }
                },
                "expected_revision": revision,
            },
        )
        assert reframed.status == 200
        reframed_record = reframed.json()["annotation"]
        frame_source = reframed_record["source"]
        _assert_rect(
            frame_source["normalized"],
            {"x": 0.25, "y": 0.0, "width": 0.25, "height": 0.5},
        )
        _assert_rect(
            frame_source["pixel"],
            {"x": 16.0, "y": 0.0, "width": 16.0, "height": 24.0},
        )
        assert frame_source["within_source"] is True
        assert reframed_record["transform"]["reframe"] == {
            "x": 0.25,
            "y": 0.0,
            "width": 0.5,
            "height": 1.0,
        }
        assert reframed_record["reference"]["transform"]["reframe"] == {
            "x": 0.25,
            "y": 0.0,
            "width": 0.5,
            "height": 1.0,
        }
    finally:
        server.stop()


def _candidate_operations():
    return [
        {
            "op": "trim",
            "track": "V1",
            "clip_id": "blue",
            "span": {"start": 24, "end": 46},
        },
        {
            "op": "mix",
            "track": "A1",
            "clip_id": "voice",
            "settings": {"gain_db": -6},
        },
        {
            "op": "captions",
            "cues": [{"span": {"start": 24, "end": 46}, "text": "Hello desk"}],
            "append": True,
        },
        {
            "op": "picture",
            "track": "V1",
            "clip_id": "base",
            "settings": {
                "scale": 1.1,
                "rotation": 10,
                "opacity": 0.9,
                "keys": [
                    {"channel": "opacity", "frame": 0, "value": 1.0},
                    {"channel": "opacity", "frame": 10, "value": 0.4},
                ],
            },
        },
    ]


def test_desk_candidate_lifecycle_shared_engine_preview_and_sse_replay(desk_store):
    server = _start_desk(desk_store)
    try:
        client = HttpClient(server.url)
        r0 = desk_store.load().revision
        seq_start = client.request("/api/desk/timeline").json()["event_seq"]
        ready_stream = EventStream(
            server.url + f"/api/events?since={seq_start}",
            match=lambda record: (
                record["event"] == "candidate"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "ready"
            ),
        ).start()
        assert ready_stream.hello.wait(5)
        created = client.request(
            "/api/desk/candidates",
            method="POST",
            body={
                "title": "Opening trim, gain, caption and transform",
                "operations": _candidate_operations(),
                "expected_revision": r0,
                "window": {"start": 0, "end": 2},
                "render": True,
            },
        )
        assert created.status == 200
        created_data = created.json()
        candidate = created_data["candidate"]
        candidate_id = candidate["id"]
        assert candidate_id.startswith("cand-")
        assert candidate["status"] == "open"
        assert candidate["changed"] is True
        assert candidate["operation_kinds"] == [
            "trim",
            "mix",
            "captions",
            "picture",
        ]
        assert candidate["base_revision"] == r0
        assert candidate["stale"] is False
        assert candidate["stale_reason"] is None
        assert candidate["window"] == {"start": 0, "end": 2, "length": 2}
        preview = candidate["preview"]
        assert preview["status"] == "ready"
        assert preview["stale"] is False
        for side in ("base", "candidate"):
            meta = preview[side]
            assert meta["bytes"] > 0
            assert meta["width"] == 64 and meta["height"] == 48
            assert meta["version"] == 1
            assert meta["media_url"] == (
                f"/api/desk/candidates/{candidate_id}/media?side={side}"
            )
        assert candidate["media_urls"] == {
            "base": f"/api/desk/candidates/{candidate_id}/media?side=base",
            "candidate": (
                f"/api/desk/candidates/{candidate_id}/media?side=candidate"
            ),
        }
        assert created_data["revision"] == r0
        assert ready_stream.done.wait(5)
        assert ready_stream.error is None and ready_stream.matched
        progress = ready_stream.records_for(
            lambda record: (
                record["event"] == "candidate"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "progress"
            )
        )
        sides = {event["data"]["data"].get("side") for event in progress}
        assert {"base", "candidate"} <= sides
        ready_event = ready_stream.records_for(
            lambda record: (
                record["event"] == "candidate"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "ready"
            )
        )[-1]
        assert ready_event["data"]["data"]["candidate"]["id"] == candidate_id
        assert (
            ready_event["data"]["data"]["candidate"]["preview"]["status"]
            == "ready"
        )

        media_url = candidate["media_urls"]["candidate"]
        media = client.request(media_url)
        assert media.status == 200
        assert media.headers["Content-Type"] == "video/mp4"
        assert media.body[4:8] == b"ftyp"
        assert media.headers["ETag"] == f'"{preview["candidate"]["etag"]}"'
        ranged = client.request(media_url, headers={"Range": "bytes=0-63"})
        assert ranged.status == 206
        assert len(ranged.body) == 64
        assert ranged.headers["Content-Range"].startswith("bytes 0-63/")
        cached = client.request(
            media_url, headers={"If-None-Match": media.headers["ETag"]}
        )
        assert cached.status == 304
        bad_side = client.request(
            f"/api/desk/candidates/{candidate_id}/media?side=nope"
        )
        assert bad_side.status == 400

        missing_expected = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={"action": "accept"},
        )
        assert missing_expected.status == 400
        assert missing_expected.json()["error"]["code"] == "invalid_request"
        wrong_expected = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={"action": "accept", "expected_revision": r0 - 1},
        )
        assert wrong_expected.status == 409
        assert wrong_expected.json()["error"]["code"] == "revision_conflict"
        assert (
            wrong_expected.json()["error"]["details"]["reason"]
            == "expected_revision_mismatch"
        )
        assert desk_store.load().revision == r0

        second = client.request(
            "/api/desk/candidates",
            method="POST",
            body={
                "title": "Voice gain -3",
                "operations": [
                    {
                        "op": "mix",
                        "track": "A1",
                        "clip_id": "voice",
                        "settings": {"gain_db": -3},
                    }
                ],
                "expected_revision": r0,
                "render": False,
            },
        ).json()["candidate"]
        assert second["preview"]["status"] == "not_rendered"
        not_ready = client.request(
            f"/api/desk/candidates/{second['id']}/media?side=base"
        )
        assert not_ready.status == 404
        assert not_ready.json()["error"]["code"] == "preview_not_ready"
        accepted_second = client.request(
            f"/api/desk/candidates/{second['id']}",
            method="POST",
            body={"action": "accept", "expected_revision": r0},
        )
        assert accepted_second.status == 200
        assert accepted_second.json()["revision"] == r0 + 1
        assert accepted_second.json()["candidate"]["status"] == "accepted"

        stale = client.request(f"/api/desk/candidates/{candidate_id}").json()[
            "candidate"
        ]
        assert stale["stale"] is True
        assert stale["stale_reason"] == "revision_changed"
        assert stale["current_revision"] == r0 + 1
        open_list = client.request("/api/desk/candidates?status=open").json()
        assert [item["id"] for item in open_list["candidates"]] == [candidate_id]
        assert open_list["candidates"][0]["stale"] is True

        stale_accept = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={"action": "accept", "expected_revision": r0 + 1},
        )
        assert stale_accept.status == 409
        assert stale_accept.json()["error"]["code"] == "stale_preview"
        assert stale_accept.json()["error"]["details"]["rebase_required"] is True
        current = desk_store.load()
        assert current.revision == r0 + 1
        current_audio = next(
            track for track in current.sequence("main").tracks if track.id == "A1"
        )
        assert current_audio.clips[0].mix.gain_db == -3

        stale_fine = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={
                "action": "fine_tune",
                "expected_revision": r0 + 1,
                "rebase": False,
                "title": "No rebase",
            },
        )
        assert stale_fine.status == 409
        assert stale_fine.json()["error"]["code"] == "stale_preview"
        fine = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={
                "action": "fine_tune",
                "expected_revision": r0 + 1,
                "rebase": True,
                "render": True,
                "window": {"start": 0, "end": 2},
                "title": "Opening trim v2",
            },
        )
        assert fine.status == 200
        fine_candidate = fine.json()["candidate"]
        assert fine_candidate["version"] == 2
        assert fine_candidate["title"] == "Opening trim v2"
        assert fine_candidate["base_revision"] == r0 + 1
        assert fine_candidate["stale"] is False
        assert fine_candidate["preview"]["status"] == "ready"
        accepted = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={
                "action": "accept",
                "expected_revision": r0 + 1,
                "client_id": "reviewer-a",
            },
        )
        assert accepted.status == 200
        accepted_data = accepted.json()
        assert accepted_data["revision"] == r0 + 2
        assert accepted_data["changed"] is True
        assert accepted_data["candidate"]["status"] == "accepted"
        assert accepted_data["candidate"]["accepted_revision"] == r0 + 2
        assert accepted_data["candidate"]["resolution"]["client_id"] == "reviewer-a"
        final = desk_store.load()
        assert final.revision == r0 + 2
        sequence = final.sequence("main")
        tracks = {track.id: track for track in sequence.tracks}
        video = tracks["V1"]
        blue = next(clip for clip in video.clips if clip.id == "blue")
        base = next(clip for clip in video.clips if clip.id == "base")
        voice = tracks["A1"].clips[0]
        assert blue.span.start == 24 and blue.span.end == 46
        assert voice.mix.gain_db == pytest.approx(-6)
        assert base.picture.scale == pytest.approx(1.1)
        assert base.picture.rotation == pytest.approx(10)
        assert base.picture.opacity == pytest.approx(0.9)
        assert [(key.channel, key.frame) for key in base.picture.keys] == [
            ("opacity", 0),
            ("opacity", 10),
        ]
        assert base.picture.keys[0].value == pytest.approx(1.0)
        assert base.picture.keys[1].value == pytest.approx(0.4)
        assert [cue.text for cue in sequence.cues] == ["Hello desk"]
        assert sequence.cues[0].span.start == 24
        assert sequence.cues[0].span.end == 46
        refreshed_timeline = client.request("/api/desk/timeline").json()
        summary = next(
            clip
            for track in refreshed_timeline["tracks"]
            for clip in track["clips"]
            if clip["id"] == "base"
        )
        assert summary["picture"]["key_count"] == 2
        assert summary["picture"]["key_channels"] == ["opacity"]

        reaccept = client.request(
            f"/api/desk/candidates/{candidate_id}",
            method="POST",
            body={"action": "accept", "expected_revision": r0 + 2},
        )
        assert reaccept.status == 409
        assert reaccept.json()["error"]["code"] == "candidate_closed"

        seq_before_third = client.request("/api/desk/timeline").json()["event_seq"]
        third = client.request(
            "/api/desk/candidates",
            method="POST",
            body={
                "title": "Discard me",
                "operations": [
                    {
                        "op": "mix",
                        "track": "A1",
                        "clip_id": "voice",
                        "settings": {"gain_db": -9},
                    }
                ],
                "expected_revision": r0 + 2,
                "render": False,
            },
        ).json()["candidate"]
        rejected = client.request(
            f"/api/desk/candidates/{third['id']}",
            method="POST",
            body={
                "action": "reject",
                "reason": "Superseded",
                "client_id": "reviewer-b",
            },
        )
        assert rejected.status == 200
        assert rejected.json()["candidate"]["status"] == "rejected"
        assert rejected.json()["revision"] == r0 + 2
        assert desk_store.load().revision == r0 + 2
        assert (
            client.request(
                f"/api/desk/candidates/{third['id']}",
                method="POST",
                body={"action": "accept", "expected_revision": r0 + 2},
            ).status
            == 409
        )
        assert (
            client.request(
                f"/api/desk/candidates/{third['id']}",
                method="POST",
                body={"action": "reject"},
            ).status
            == 409
        )

        replay = EventStream(
            server.url + "/api/events?since=0",
            headers={"Last-Event-ID": str(seq_before_third)},
            match=lambda record: (
                record["event"] == "candidate"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("action") == "rejected"
                and record["data"]["data"].get("candidate_id") == third["id"]
            ),
        ).start()
        assert replay.hello.wait(5)
        assert replay.done.wait(5)
        assert replay.error is None and replay.matched
        assert replay.hello_payload["since"] == seq_before_third
        replayed = [
            record
            for record in replay.records
            if record["event"] not in ("hello", "message")
        ]
        assert replayed
        assert all(record["data"]["seq"] > seq_before_third for record in replayed)
        rejected_events = [
            record
            for record in replayed
            if record["data"]["data"].get("action") == "rejected"
        ]
        assert len(rejected_events) == 1
        assert rejected_events[0]["id"] == str(rejected_events[0]["data"]["seq"])
        assert rejected_events[0]["data"]["data"]["candidate"]["status"] == (
            "rejected"
        )
        assert any(
            record["data"]["data"].get("action") == "created" for record in replayed
        )
    finally:
        server.stop()


def test_desk_html_node_syntax_and_core_functions(tmp_path):
    html_path = Path(desk.__file__).with_name("desk.html")
    html = html_path.read_text(encoding="utf8")
    assert "<script src" not in html
    assert "http://" not in html and "https://" not in html
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
    assert len(scripts) == 1
    script = scripts[0]
    script_path = tmp_path / "desk_script.js"
    script_path.write_text(script, encoding="utf8")
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js runtime required for JavaScript checks")
    checked = subprocess.run(
        [node, "--check", str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr

    harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function approx(actual, expected, tol = 1e-9) {
  assert.ok(Math.abs(actual - expected) <= tol, `${actual} != ${expected}`);
}
function makeElement(id) {
  return {
    id: id || "",
    style: {},
    dataset: {},
    classList: { toggle() {}, add() {}, remove() {} },
    textContent: "",
    innerHTML: "",
    value: "",
    max: "",
    min: "",
    checked: false,
    hidden: false,
    className: "",
    title: "",
    width: 0,
    height: 0,
    disabled: false,
    addEventListener() {},
    removeEventListener() {},
    getBoundingClientRect() {
      return { left: 78, top: 0, width: 640, height: 48, right: 718, bottom: 48 };
    },
    getContext() { return null; },
    appendChild() {},
    setAttribute() {},
    closest() { return null; },
    focus() {},
  };
}
const elements = new Map();
function getElement(id) {
  if (!elements.has(id)) elements.set(id, makeElement(id));
  return elements.get(id);
}
const documentStub = {
  readyState: "loading",
  addEventListener() {},
  getElementById: getElement,
  querySelectorAll() { return []; },
  createElement(tag) { return makeElement(tag); },
  body: makeElement("body"),
};
const storage = new Map();
const localStorageStub = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
};
const context = vm.createContext({
  document: documentStub,
  window: { addEventListener() {} },
  localStorage: localStorageStub,
  console,
  setTimeout,
  clearTimeout,
  URLSearchParams,
  AbortController,
  fetch() { throw new Error("fetch disabled in stub"); },
});
const source = fs.readFileSync(process.argv[2], "utf8");
vm.runInContext(source, context, { filename: "desk.html.js" });
const api = context.OpenScissorsDesk;
assert.ok(api && typeof api.frameToTimecode === "function");

assert.equal(api.frameToTimecode(42, 24), "00:00:01:18");
assert.equal(api.frameToTimecode(23, 24), "00:00:00:23");
assert.equal(api.frameToTimecode(24, 24), "00:00:01:00");
assert.equal(api.clampFrame(-3, 48), 0);
assert.equal(api.clampFrame(50, 48), 47);
assert.equal(api.frameAtClientX(78 + 320, 78, 640, 48), 24);
const rect = api.normalizeRectFromPoints(0.2, 0.8, 0.6, 0.4);
approx(rect.x, 0.2);
approx(rect.y, 0.4);
approx(rect.width, 0.4);
approx(rect.height, 0.4);
assert.equal(
  api.rectStyle({ x: 0.1, y: 0.2, width: 0.3, height: 0.4 }),
  "left:10.0000%;top:20.0000%;width:30.0000%;height:40.0000%;"
);
assert.equal(api.wipeClipPath(0.25), "inset(0 0 0 25.00%)");
assert.equal(api.nextShuttleRate(0, "l"), 1);
assert.equal(api.nextShuttleRate(1, "l"), 2);
assert.equal(api.nextShuttleRate(2, "l"), 4);
assert.equal(api.nextShuttleRate(4, "l"), 4);
assert.equal(api.nextShuttleRate(0, "j"), -1);
assert.equal(api.nextShuttleRate(-1, "j"), -2);
assert.equal(api.nextShuttleRate(-2, "j"), -4);
assert.equal(api.nextShuttleRate(-4, "k"), 0);
assert.equal(JSON.stringify(api.keyboardCommand(" ", {})), JSON.stringify({ type: "toggle_play" }));
assert.equal(JSON.stringify(api.keyboardCommand("ArrowRight", { shift: true })), JSON.stringify({ type: "step", delta: 10 }));
assert.equal(JSON.stringify(api.keyboardCommand("r", {})), JSON.stringify({ type: "toggle_draw" }));
assert.equal(api.keyboardCommand("r", { ctrl: true }), null);
assert.equal(api.stepForPlayback(47, 1, 48, true, 0, 48), 0);
assert.equal(api.stepForPlayback(0, -1, 48, true, 0, 48), 47);
assert.equal(api.stepForPlayback(47, 1, 48, false, 0, 48), 47);
assert.equal(api.tickStep(1, 24), 42);
assert.equal(api.escapeHtml("<b>&\"'"), "&lt;b&gt;&amp;&quot;&#39;");
assert.equal(
  JSON.stringify(api.parseOperationsJson('[{"op":"trim"}]')),
  JSON.stringify([{ op: "trim" }])
);
assert.throws(() => api.parseOperationsJson("{}"));
assert.throws(() => api.parseOperationsJson("[]"));
const parsed = api.parseSseEvents(
  "retry: 1000\n\nevent: hello\ndata: {\"session_id\":\"s\"}\n\n" +
  "id: 7\nevent: annotation\ndata: {\"a\":1}\n\n" +
  "id: 8\ndata: line one\ndata: line two\n\n" +
  "id: 9\nevent: partial\n"
);
assert.equal(parsed.events.length, 3);
assert.equal(parsed.events[0].event, "hello");
assert.equal(parsed.events[0].data.session_id, "s");
assert.equal(parsed.events[1].id, "7");
assert.equal(parsed.events[1].event, "annotation");
assert.equal(parsed.events[1].data.a, 1);
assert.equal(parsed.events[2].data, "line one\nline two");
assert.equal(parsed.rest, "id: 9\nevent: partial\n");

api.initDesk({ load: false, connect: false });
api.applyDeskState({
  session_id: "sess-test",
  sequence: "main",
  sequences: ["main"],
  revision: 3,
  digest: "abcdef0123456789",
  duration_frames: 48,
  fps: 24,
  width: 64,
  height: 48,
  capabilities: { collaboration: false },
  endpoints: {},
  collaboration: { enabled: false },
});
assert.equal(api.state.revision, 3);
assert.equal(api.state.loopStart, 0);
assert.equal(api.state.loopEnd, 48);
assert.equal(api.state.loopInitialized, true);
assert.equal(elements.get("timecode").textContent, "00:00:00:00");
assert.equal(elements.get("frameReadout").textContent, "frame 0");
assert.equal(elements.get("loopEndInput").value, "48");
assert.equal(api.updateTimecodeDom(42), 42);
assert.equal(elements.get("timecode").textContent, "00:00:01:18");
assert.equal(elements.get("frameReadout").textContent, "frame 42");
assert.equal(elements.get("scrub").value, "42");
assert.equal(api.updateTimecodeDom(999), 47);
assert.equal(elements.get("timecode").textContent, "00:00:01:23");
console.log("desk-js-ok");
"""
    harness_path = tmp_path / "desk_harness.js"
    harness_path.write_text(harness, encoding="utf8")
    exercised = subprocess.run(
        [node, str(harness_path), str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert exercised.returncode == 0, exercised.stderr
    assert "desk-js-ok" in exercised.stdout


def test_desk_cli_command_parser_and_execute_wiring(tmp_path, monkeypatch, capsys):
    import argparse

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    desk.add_commands(subparsers)
    args = parser.parse_args(
        [
            "desk",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--sequence",
            "main",
            "--range",
            "4",
            "8",
            "--poll-interval",
            "0.05",
        ]
    )
    assert args.command == "desk"
    assert args.host == "127.0.0.1"
    assert args.port == 0
    assert args.sequence == "main"
    assert args.window == [4, 8]
    assert args.poll_interval == 0.05
    assert args.open_browser is False

    captured = {}

    class FakeSession:
        session_id = "desk-cli"

    class FakeServer:
        def __init__(self, store, **kwargs):
            captured["store"] = store
            captured["kwargs"] = kwargs
            self.url = "http://127.0.0.1:4321"
            self.stopped = True
            self._thread = None
            self.session = FakeSession()
            self.stopped_called = False

        def start(self):
            captured["started"] = True
            return self

        def stop(self):
            self.stopped_called = True

    monkeypatch.setattr(desk, "DeskServer", FakeServer)
    store = Store(tmp_path / "cli.osc.json")
    result = desk.execute(store, args)
    assert captured["store"] is store
    assert captured["started"] is True
    assert captured["kwargs"]["host"] == "127.0.0.1"
    assert captured["kwargs"]["port"] == 0
    assert captured["kwargs"]["sequence"] == "main"
    assert captured["kwargs"]["poll_interval"] == 0.05
    assert captured["kwargs"]["default_window"] == FrameRange(start=4, end=8)
    assert captured["kwargs"]["collab_broker"] is None
    assert "OpenScissors review desk: http://127.0.0.1:4321" in capsys.readouterr().err
    assert result == {
        "url": "http://127.0.0.1:4321",
        "stopped": True,
        "desk": True,
        "session_id": "desk-cli",
    }

