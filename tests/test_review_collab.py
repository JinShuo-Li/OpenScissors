import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

import pytest

from openscissors import Project, Sequence, desk
from openscissors.collab import FileCollabBroker
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.media import probe
from openscissors.store import Store

HAS_FFMPEG = all(shutil.which(item) for item in ("ffmpeg", "ffprobe"))
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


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
            with LOCAL_OPENER.open(request, timeout=timeout) as response:
                return Response(response.status, response.headers, response.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, exc.headers, exc.read())


class EventStream:
    def __init__(self, url, *, match=None, timeout=15):
        self.url = url
        self.match = match
        self.timeout = timeout
        self.records = []
        self.error = None
        self.matched = False
        self.hello = threading.Event()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        return self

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
            self.records.append(record)
            if record["event"] == "hello":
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
                self.url, headers={"Accept": "text/event-stream"}
            )
            with LOCAL_OPENER.open(request, timeout=self.timeout) as response:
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
            self.hello.set()
            self.done.set()


def _start_desk(store, **kwargs):
    server = desk.DeskServer(store, poll_interval=0.05, sse_heartbeat=0.2, **kwargs)
    server.start()
    return server


def _join(client, client_id, user):
    response = client.request(
        "/api/collab",
        method="POST",
        body={"action": "join", "client_id": client_id, "user": user},
    )
    assert response.status == 200
    data = response.json()
    assert data["ok"] is True
    assert data["client_id"] == client_id
    return data


def test_desk_collab_same_clip_conflict_and_disjoint_track_rebase(
    desk_store, tmp_path
):
    log_path = tmp_path / ".osc" / "collab" / "multi.jsonl"
    broker = FileCollabBroker(
        desk_store.path,
        log_path,
        session_id="desk-multi",
        root=desk_store.path.parent,
    )
    server = _start_desk(desk_store, collab_broker=broker)
    try:
        client = HttpClient(server.url)
        r0 = desk_store.load().revision
        state = client.request("/api/desk/state").json()
        assert state["capabilities"]["collaboration"] is True
        assert state["collaboration"]["enabled"] is True
        assert state["collaboration"]["state_url"] == "/api/collab/state"
        assert state["collaboration"]["submit_url"] == "/api/collab"

        alice = _join(client, "alice", "Alice")
        assert alice["session_id"] == "desk-multi"
        assert alice["protocol"] == "openscissors.collab/1"
        _join(client, "bob", "Bob")
        _join(client, "carol", "Carol")
        snapshot = client.request("/api/collab/state").json()
        assert snapshot["ok"] is True
        assert snapshot["format"] == "openscissors.collab.snapshot/1"
        assert [item["client_id"] for item in snapshot["clients"]] == [
            "alice",
            "bob",
            "carol",
        ]
        assert snapshot["revision"] == r0

        a_ops = [
            {
                "op": "picture",
                "track": "V1",
                "clip_id": "base",
                "settings": {"scale": 0.5},
            }
        ]
        applied = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "alice",
                "operations": a_ops,
                "expected_revision": r0,
            },
        )
        assert applied.status == 200
        applied_data = applied.json()
        assert applied_data["ok"] is True
        assert applied_data["status"] == "applied"
        assert applied_data["revision"] == r0 + 1
        assert applied_data["changed"] is True
        assert applied_data["conflict"] is None

        b_ops = [
            {
                "op": "picture",
                "track": "V1",
                "clip_id": "base",
                "settings": {"scale": 0.25},
            }
        ]
        conflict_response = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "bob",
                "operations": b_ops,
                "expected_revision": r0,
            },
        )
        assert conflict_response.status == 409
        conflict_data = conflict_response.json()
        assert conflict_data["ok"] is False
        assert conflict_data["error"]["code"] == "revision_conflict"
        conflict = conflict_data["conflict"]
        assert conflict["status"] == "open"
        assert conflict["client_id"] == "bob"
        assert conflict["reason"] == "resource_conflict"
        assert conflict["expected_revision"] == r0
        assert conflict["current_revision"] == r0 + 1
        assert len(conflict["operations"]) == 1
        conflict_op = conflict["operations"][0]
        assert conflict_op["op"] == "picture"
        assert conflict_op["track"] == "V1"
        assert conflict_op["clip_id"] == "base"
        assert conflict_op["settings"]["scale"] == pytest.approx(0.25)
        assert conflict["tracks"] == ["V1"]
        assert conflict["clips"] == ["base"]
        assert {"track:V1", "clip:base"} <= set(conflict["overlapping_resources"])

        after_conflict = desk_store.load()
        assert after_conflict.revision == r0 + 1
        current_tracks = {
            track.id: track for track in after_conflict.sequence("main").tracks
        }
        assert current_tracks["V1"].clips[0].picture.scale == pytest.approx(0.5)
        assert current_tracks["A1"].clips[0].mix.gain_db == pytest.approx(0)

        c_ops = [
            {
                "op": "mix",
                "track": "A1",
                "clip_id": "voice",
                "settings": {"gain_db": -6},
            }
        ]
        rebased_response = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "carol",
                "operations": c_ops,
                "expected_revision": r0,
                "policy": "rebase",
            },
        )
        assert rebased_response.status == 200
        rebased = rebased_response.json()
        assert rebased["ok"] is True
        assert rebased["status"] == "rebased"
        assert rebased["revision"] == r0 + 2
        assert rebased["base_revision"] == r0 + 1
        assert rebased["rebased_from"] == r0
        assert rebased["expected_revision"] == r0
        assert rebased["changed"] is True
        assert rebased["conflict"] is None

        final_project = desk_store.load()
        assert final_project.revision == r0 + 2
        final_tracks = {
            track.id: track for track in final_project.sequence("main").tracks
        }
        assert final_tracks["V1"].clips[0].picture.scale == pytest.approx(0.5)
        assert final_tracks["A1"].clips[0].mix.gain_db == pytest.approx(-6)

        desk_state = client.request("/api/desk/state").json()
        assert desk_state["revision"] == r0 + 2
        timeline = client.request("/api/desk/timeline").json()
        clips = {
            clip["id"]: clip
            for track in timeline["tracks"]
            for clip in track["clips"]
        }
        assert clips["base"]["picture"]["scale"] == pytest.approx(0.5)
        assert clips["voice"]["mix"]["gain_db"] == pytest.approx(-6)
        snapshot = client.request("/api/collab/state").json()
        assert snapshot["revision"] == r0 + 2
        assert snapshot["project_digest"] == desk_state["digest"]
        assert [item["id"] for item in snapshot["conflicts"]] == [conflict["id"]]
        assert snapshot["conflicts"][0]["status"] == "open"
    finally:
        server.stop()

    lines = [line for line in log_path.read_text(encoding="utf8").splitlines() if line.strip()]
    assert lines
    assert all(isinstance(json.loads(line), dict) for line in lines)
    reopened = FileCollabBroker(
        desk_store.path,
        log_path,
        session_id="desk-multi",
        root=desk_store.path.parent,
    )
    replayed = reopened.handle({"action": "snapshot"})
    assert replayed["ok"] is True
    assert replayed["revision"] == r0 + 2
    assert replayed["project_digest"] == desk_state["digest"]
    assert [item["id"] for item in replayed["conflicts"]] == [conflict["id"]]
    assert [item["client_id"] for item in replayed["clients"]] == [
        "alice",
        "bob",
        "carol",
    ]


def test_desk_human_agent_handoff_reopen_and_local_annotations(
    desk_store, tmp_path, capsys
):
    log_path = tmp_path / ".osc" / "collab" / "review.jsonl"
    broker = FileCollabBroker(
        desk_store.path,
        log_path,
        session_id="desk-review",
        root=desk_store.path.parent,
    )
    server = _start_desk(desk_store, collab_broker=broker)
    try:
        client = HttpClient(server.url)
        r0 = desk_store.load().revision

        local_response = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Private reviewer note",
                "frame": 1,
                "geometry": {
                    "normalized": {
                        "x": 0.2,
                        "y": 0.2,
                        "width": 0.3,
                        "height": 0.2,
                    }
                },
                "shared": False,
                "client_id": "human-desk",
            },
        )
        assert local_response.status == 200
        local_annotation = local_response.json()["annotation"]
        assert local_annotation["shared"] is False

        shared_response = client.request(
            "/api/desk/annotations",
            method="POST",
            body={
                "comment": "Shared label note for the agent",
                "frame": 1,
                "geometry": {
                    "normalized": {
                        "x": 0.4,
                        "y": 0.3,
                        "width": 0.2,
                        "height": 0.2,
                    }
                },
                "shared": True,
                "client_id": "human-desk",
            },
        )
        assert shared_response.status == 200
        shared_annotation = shared_response.json()["annotation"]
        shared_reference = shared_annotation["reference"]

        candidate_response = client.request(
            "/api/desk/candidates",
            method="POST",
            body={
                "title": "Lower voice",
                "operations": [
                    {
                        "op": "mix",
                        "track": "A1",
                        "clip_id": "voice",
                        "settings": {"gain_db": -4},
                    }
                ],
                "expected_revision": r0,
                "render": False,
            },
        )
        assert candidate_response.status == 200
        candidate = candidate_response.json()["candidate"]
        assert candidate["status"] == "open"
        assert candidate["base_revision"] == r0
        assert candidate["preview"]["status"] == "not_rendered"

        selection_at_2 = client.request(
            "/api/desk/selection?frame=2&sequence=main"
        ).json()
        handoff_one = client.request(
            "/api/desk/handoff",
            method="POST",
            body={
                "from": "human",
                "to": "agent",
                "note": "Please tighten the voice and check the label",
                "frame": 2,
                "client_id": "human-desk",
            },
        )
        assert handoff_one.status == 200
        first = handoff_one.json()["handoff"]
        assert first["id"] == "handoff-1"
        assert first["sequence"] == "main"
        assert first["direction"] == "human_to_agent"
        assert first["from"] == {"id": "human", "role": "human", "name": "human"}
        assert first["to"] == {"id": "agent", "role": "agent", "name": "agent"}
        assert first["note"] == "Please tighten the voice and check the label"
        assert first["reply_to"] is None
        assert first["revision"] == r0
        assert first["playhead"] == {
            "frame": 2,
            "timecode": "00:00:00:02",
            "time_seconds": pytest.approx(2 / 24),
        }
        assert first["selection"] == selection_at_2
        assert first["annotations"] == [shared_reference]
        assert [item["id"] for item in first["annotations"]] == [
            shared_annotation["id"]
        ]
        assert local_annotation["id"] not in [
            item["id"] for item in first["annotations"]
        ]
        assert len(first["candidates"]) == 1
        snapshot_candidate = first["candidates"][0]
        assert snapshot_candidate["id"] == candidate["id"]
        assert snapshot_candidate["title"] == "Lower voice"
        assert snapshot_candidate["version"] == 1
        assert snapshot_candidate["base_revision"] == r0
        assert snapshot_candidate["changed"] is True
        assert snapshot_candidate["stale"] is False
        assert snapshot_candidate["operation_kinds"] == ["mix"]

        agent = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "join",
                "client_id": "agent-worker",
                "user": "Agent Worker",
            },
        )
        assert agent.status == 200 and agent.json()["ok"] is True
        applied = client.request(
            "/api/collab",
            method="POST",
            body={
                "action": "submit",
                "client_id": "agent-worker",
                "operations": [
                    {
                        "op": "picture",
                        "track": "V1",
                        "clip_id": "base",
                        "settings": {"scale": 0.9},
                    }
                ],
                "expected_revision": r0,
            },
        )
        assert applied.status == 200
        assert applied.json()["status"] == "applied"
        assert applied.json()["revision"] == r0 + 1

        agent_state = client.request("/api/desk/state").json()
        assert agent_state["revision"] == r0 + 1
        assert agent_state["capabilities"]["collaboration"] is True
        agent_timeline = client.request("/api/desk/timeline").json()
        agent_clips = {
            clip["asset"]: clip["picture"]["scale"]
            for track in agent_timeline["tracks"]
            for clip in track["clips"]
            if clip["id"] == "base"
        }
        assert agent_clips["red"] == pytest.approx(0.9)

        agent_visible = client.request(
            "/api/desk/annotations?sequence=main&client_id=agent-worker"
        ).json()
        assert [item["id"] for item in agent_visible["annotations"]] == [
            shared_annotation["id"]
        ]
        agent_local_get = client.request(
            f"/api/desk/annotations/{local_annotation['id']}"
            "?client_id=agent-worker"
        )
        assert agent_local_get.status == 404
        assert agent_local_get.json()["error"]["code"] == "annotation_not_found"
        shared_scope = client.request(
            "/api/desk/annotations?sequence=main&scope=shared"
        ).json()
        assert [item["id"] for item in shared_scope["annotations"]] == [
            shared_annotation["id"]
        ]
        owner_scope = client.request(
            "/api/desk/annotations?sequence=main&scope=local"
        ).json()
        assert [item["id"] for item in owner_scope["annotations"]] == [
            local_annotation["id"]
        ]
        stale_candidate = client.request(
            f"/api/desk/candidates/{candidate['id']}"
        ).json()["candidate"]
        assert stale_candidate["stale"] is True
        assert stale_candidate["stale_reason"] == "revision_changed"

        handoff_stream = EventStream(
            server.url + "/api/events?since=0",
            match=lambda record: (
                record["event"] == "handoff"
                and isinstance(record["data"], dict)
                and record["data"].get("data", {}).get("handoff_id")
                == "handoff-2"
            ),
        ).start()
        assert handoff_stream.hello.wait(5)
        handoff_two = client.request(
            "/api/desk/handoff",
            method="POST",
            body={
                "from": "agent-worker",
                "to": "human-desk",
                "reply_to": "handoff-1",
                "note": "Voice tightened; refresh preview before accepting",
                "frame": 5,
                "client_id": "agent-worker",
            },
        )
        assert handoff_two.status == 200
        second = handoff_two.json()["handoff"]
        assert second["id"] == "handoff-2"
        assert second["direction"] == "agent_to_human"
        assert second["reply_to"] == "handoff-1"
        assert second["from"]["role"] == "agent"
        assert second["to"]["role"] == "human"
        assert second["revision"] == r0 + 1
        assert second["digest"] == agent_state["digest"]
        assert second["playhead"]["frame"] == 5
        assert second["playhead"]["timecode"] == "00:00:00:05"
        assert second["selection"]["object"]["id"] == "base"
        assert second["annotations"] == [shared_reference]
        assert len(second["candidates"]) == 1
        assert second["candidates"][0]["id"] == candidate["id"]
        assert second["candidates"][0]["stale"] is True
        assert handoff_stream.done.wait(5)
        assert handoff_stream.error is None and handoff_stream.matched
        event = handoff_stream.records[-1]
        assert event["data"]["kind"] == "handoff"
        assert event["data"]["data"]["action"] == "created"
        assert event["data"]["data"]["handoff"]["id"] == "handoff-2"

        handoffs_response = client.request("/api/desk/handoff?sequence=main")
        assert handoffs_response.status == 200
        handoffs_http = handoffs_response.json()
        assert handoffs_http["format"] == "openscissors.desk.handoffs/1"
        assert handoffs_http["count"] == 2
        assert handoffs_http["total"] == 2
        assert [item["id"] for item in handoffs_http["handoffs"]] == [
            "handoff-1",
            "handoff-2",
        ]
        assert handoffs_http["latest"]["id"] == "handoff-2"
        filtered = client.request(
            "/api/desk/handoff?sequence=main&direction=human_to_agent"
        ).json()
        assert [item["id"] for item in filtered["handoffs"]] == ["handoff-1"]
        fetched = client.request("/api/desk/handoff/handoff-1")
        assert fetched.status == 200
        assert fetched.json()["handoff"] == first
        append_only = client.request(
            "/api/desk/handoff/handoff-1", method="POST", body={"note": "edit"}
        )
        assert append_only.status == 405
        assert append_only.json()["error"]["code"] == "method_not_allowed"

        annotations_http = client.request(
            "/api/desk/annotations?sequence=main"
        ).json()
        assert annotations_http["count"] == 2
        final_state = client.request("/api/desk/state").json()
    finally:
        server.stop()

    root = desk_store.path.parent
    disk_handoffs = desk.load_handoffs(root)
    disk_annotations = desk.load_annotations(root)
    assert disk_handoffs == handoffs_http["handoffs"]
    assert disk_annotations == [
        {key: value for key, value in item.items() if key != "reference"}
        for item in annotations_http["annotations"]
    ]

    from openscissors import cli

    code = cli.main(["-p", str(desk_store.path), "show"])
    shown = json.loads(capsys.readouterr().out)
    assert code == 0
    assert shown == desk_store.load().model_dump(mode="json")

    reopened = _start_desk(desk_store, session_id="reopen-session")
    try:
        reopened_client = HttpClient(reopened.url)
        reopened_handoffs = reopened_client.request(
            "/api/desk/handoff?sequence=main"
        ).json()
        assert reopened_handoffs["handoffs"] == handoffs_http["handoffs"]
        reopened_annotations = reopened_client.request(
            "/api/desk/annotations?sequence=main"
        ).json()
        assert (
            reopened_annotations["annotations"]
            == annotations_http["annotations"]
        )
        reopened_state = reopened_client.request("/api/desk/state").json()
        assert reopened_state["revision"] == final_state["revision"]
        assert reopened_state["digest"] == final_state["digest"]
        assert reopened_state["counts"]["handoffs"] == 2
        assert reopened_state["counts"]["annotations"] == 2
    finally:
        reopened.stop()

    replayed_broker = FileCollabBroker(
        desk_store.path,
        log_path,
        session_id="desk-review",
        root=root,
    )
    replayed = replayed_broker.handle({"action": "snapshot"})
    assert replayed["ok"] is True
    assert replayed["revision"] == final_state["revision"]
    assert replayed["project_digest"] == final_state["digest"]
    assert [item["client_id"] for item in replayed["clients"]] == [
        "agent-worker"
    ]
