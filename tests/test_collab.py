import json
import threading

import pytest

from openscissors import (
    Asset,
    Clip,
    FrameRange,
    Project,
    ProtectedRange,
    Sequence,
    Track,
)
from openscissors.collab import (
    ClientError,
    CollabBroker,
    CollabSession,
    FileCollabBroker,
    LockConflictError,
    OperationRejectedError,
    OwnershipConflictError,
    RevisionConflictError,
    SessionClosedError,
)
from openscissors.edit import Move, Place
from openscissors.store import Store


def _project():
    return Project(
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
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="one",
                                asset="cam",
                                source_in=1,
                                span=FrameRange(start=10, end=40),
                            )
                        ],
                    ),
                    Track(id="V2", kind="video"),
                    Track(id="A1", kind="audio"),
                ],
            )
        ],
    )


def _session(tmp_path, session_id="session-1"):
    store = Store(tmp_path / "project.osc.json")
    store.create(_project())
    log_path = tmp_path / "logs" / f"{session_id}.jsonl"
    session = CollabSession(
        store, session_id=session_id, log_path=log_path, root=tmp_path
    )
    return store, session, CollabBroker(session), log_path


def _move(clip_id="one", track="V1", at=20):
    return {"op": "move", "clip_id": clip_id, "track": track, "at": at}


def _place(clip_id="two", track="V2", start=0, end=10):
    return {
        "op": "place",
        "track": track,
        "clip": {
            "id": clip_id,
            "asset": "cam",
            "span": {"start": start, "end": end},
        },
    }


def _clip_map(project):
    return {
        clip.id: clip
        for track in project.sequence("main").tracks
        for clip in track.clips
    }


def test_join_presence_locks_lifecycle_and_deterministic_replay(tmp_path):
    store, session, broker, log_path = _session(tmp_path)
    first = session.snapshot()
    second = session.snapshot()
    assert first["snapshot_digest"] == second["snapshot_digest"]
    assert first["event_seq"] == second["event_seq"]
    assert first["revision"] == 0
    assert first["clients"] == []
    assert first["locks"] == []
    assert first["history"] == {
        "undo": [],
        "redo": [],
        "undo_depth": 0,
        "redo_depth": 0,
    }
    assert log_path.is_file()

    joined_a = broker.handle(
        {
            "action": "join",
            "client_id": "a",
            "user": "Alice",
            "metadata": {"cursor": "pen"},
            "selection": {
                "sequence": "main",
                "tracks": ["V1"],
                "clips": ["one"],
            },
            "transport": {"frame": 12, "playing": True, "loop": False},
        }
    )
    assert joined_a["ok"] is True
    assert joined_a["snapshot"]["clients"][0]["client_id"] == "a"
    assert joined_a["snapshot"]["presence"][0]["user"] == "Alice"
    assert joined_a["snapshot"]["presence"][0]["transport"]["frame"] == 12
    assert joined_a["snapshot"]["presence"][0]["transport"]["playing"] is True
    joined_b = broker.handle(
        {"action": "join", "client_id": "b", "user": "Bob"}
    )
    assert joined_b["ok"] is True
    duplicate = broker.handle({"action": "join", "client_id": "a"})
    assert duplicate["ok"] is False
    assert duplicate["error"]["code"] == "client_error"
    assert broker.handle({"action": "join"})["error"]["code"] == "invalid_request"
    assert broker.handle({"action": "join", "client_id": "x", "bogus": 1})[
        "error"
    ]["code"] == "invalid_request"

    presence = broker.handle(
        {
            "action": "presence",
            "client_id": "a",
            "frame": 20,
            "playing": False,
            "selection": {"sequence": "main", "clips": ["one"]},
        }
    )
    assert presence["ok"] is True
    assert presence["presence"]["transport"]["frame"] == 20
    assert presence["presence"]["transport"]["loop"] is False
    assert presence["presence"]["selection"]["clips"] == ["one"]
    bad_presence = broker.handle(
        {
            "action": "presence",
            "client_id": "ghost",
            "frame": 1,
        }
    )
    assert bad_presence["ok"] is False
    assert bad_presence["error"]["code"] == "client_error"

    lock_a = broker.handle(
        {
            "action": "lock",
            "client_id": "a",
            "track": "V1",
            "span": {"start": 10, "end": 20},
            "label": "trim",
        }
    )
    assert lock_a["ok"] is True
    assert lock_a["lock"]["id"] == "lock-1"
    assert lock_a["protected_ids"] == []
    conflict = broker.handle(
        {
            "action": "lock",
            "client_id": "b",
            "track": "V1",
            "range": {"start": 15, "end": 25},
        }
    )
    assert conflict["ok"] is False
    assert conflict["error"]["code"] == "lock_conflict"
    assert conflict["error"]["details"]["locks"][0]["id"] == "lock-1"
    lock_b = broker.handle(
        {
            "action": "lock",
            "client_id": "b",
            "track": "V1",
            "span": {"start": 20, "end": 30},
        }
    )
    assert lock_b["ok"] is True
    assert lock_b["lock"]["id"] == "lock-2"
    reused = broker.handle(
        {
            "action": "lock",
            "client_id": "a",
            "track": "V1",
            "span": {"start": 10, "end": 20},
        }
    )
    assert reused["ok"] is True
    assert reused["reused"] is True
    same_owner_overlap = broker.handle(
        {
            "action": "lock",
            "client_id": "a",
            "track": "V1",
            "span": {"start": 12, "end": 16},
        }
    )
    assert same_owner_overlap["ok"] is False
    assert same_owner_overlap["error"]["code"] == "lock_conflict"
    assert broker.handle(
        {"action": "lock", "client_id": "b", "track": "NOPE"}
    )["error"]["code"] == "operation_rejected"
    assert broker.handle(
        {
            "action": "lock",
            "client_id": "b",
            "track": "V1",
            "span": {"start": 30, "end": 99},
        }
    )["error"]["code"] == "operation_rejected"
    assert broker.handle({"action": "lock", "client_id": "a", "track": "V1", "span": {"start": 10, "end": 20}, "range": {"start": 1, "end": 2}})[
        "error"
    ]["code"] == "invalid_request"

    state = session.snapshot()
    assert [item["id"] for item in state["locks"]] == ["lock-1", "lock-2"]
    assert all("protected_ids" in item for item in state["locks"])

    ownership = broker.handle(
        {
            "action": "unlock",
            "client_id": "b",
            "lock_id": "lock-1",
        }
    )
    assert ownership["ok"] is False
    assert ownership["error"]["code"] == "ownership_conflict"
    unlocked = broker.handle(
        {"action": "unlock", "client_id": "b", "track": "V1"}
    )
    assert unlocked["ok"] is True
    assert unlocked["released_ids"] == ["lock-2"]
    assert [item["id"] for item in session.locks()] == ["lock-1"]
    left = broker.handle({"action": "leave", "client_id": "a"})
    assert left["ok"] is True
    assert left["released_locks"] == ["lock-1"]
    assert session.locks() == []
    assert [item["client_id"] for item in session.snapshot()["clients"]] == ["b"]
    assert broker.handle({"action": "leave", "client_id": "a"})["error"][
        "code"
    ] == "client_error"
    assert broker.handle({"action": "leave", "client_id": "b"})["ok"] is True

    left_seq = left["event_seq"]
    rejoined = broker.handle(
        {"action": "rejoin", "client_id": "a", "user": "Alice", "after_seq": left_seq}
    )
    assert rejoined["ok"] is True
    assert rejoined["replay_from"] == left_seq
    assert rejoined["events"]
    assert all(event["seq"] > left_seq for event in rejoined["events"])
    assert rejoined["snapshot"]["clients"][0]["client_id"] == "a"

    lines = log_path.read_text(encoding="utf8").splitlines()
    events = [json.loads(line) for line in lines if line.strip()]
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert all(
        event["format"] == "openscissors.collab.event/1"
        and event["session_id"] == "session-1"
        and "timestamp" not in event
        for event in events
    )
    kinds = {event["kind"] for event in events}
    assert {
        "session_opened",
        "client_joined",
        "presence_updated",
        "lock_acquired",
        "lock_released",
        "client_left",
        "client_rejoined",
    } <= kinds
    logged = broker.handle({"action": "events", "kinds": ["lock_acquired"]})
    assert logged["ok"] is True
    assert logged["event_seq"] == session.event_seq
    assert [event["kind"] for event in logged["events"]] == ["lock_acquired", "lock_acquired"]

    resumed = CollabSession(
        Store(store.path),
        session_id="session-1",
        log_path=log_path,
        root=tmp_path,
    )
    assert resumed.snapshot()["snapshot_digest"] == session.snapshot()["snapshot_digest"]
    replayed = session.events(after_seq=left_seq)
    assert replayed == rejoined["events"]


def test_stale_conflicts_rebase_propose_transform_and_projection(tmp_path):
    store, session, broker, log_path = _session(tmp_path, "conflicts")
    for client in ("a", "b"):
        assert broker.handle({"action": "join", "client_id": client})["ok"]

    applied = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "operations": [_move(at=20)],
            "expected_revision": 0,
        }
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["revision"] == 1
    assert applied["tracks"] == ["V1"]
    assert applied["clips"] == ["one"]

    stale = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "operations": [_move(at=25)],
            "expected_revision": 0,
        }
    )
    assert stale["ok"] is False
    assert stale["error"]["code"] == "revision_conflict"
    conflict = stale["conflict"]
    assert conflict["id"] == "conflict-1"
    assert conflict["status"] == "open"
    assert conflict["reason"] == "resource_conflict"
    assert conflict["expected_revision"] == 0
    assert conflict["current_revision"] == 1
    assert conflict["overlapping_resources"] == ["clip:one", "track:V1"]
    assert conflict["projected"]["applicable"] is True
    assert conflict["projected"]["base_revision"] == 1
    assert conflict["projected"]["changed"] is True
    assert store.load().revision == 1
    assert _clip_map(store.load())["one"].span.start == 20

    denied = broker.handle(
        {
            "action": "resolve",
            "client_id": "a",
            "conflict_id": "conflict-1",
            "resolution": "apply",
        }
    )
    assert denied["ok"] is False
    assert denied["error"]["code"] == "ownership_conflict"
    resolved = broker.handle(
        {
            "action": "resolve",
            "client_id": "b",
            "conflict_id": "conflict-1",
            "resolution": "apply",
        }
    )
    assert resolved["ok"] is True
    assert resolved["status"] == "applied"
    assert resolved["revision"] == 2
    assert resolved["conflict"]["status"] == "applied"
    assert resolved["conflict"]["resolution"]["action"] == "apply"
    assert resolved["conflict"]["resolution"]["operation_event_seq"] == resolved["event_seq"]
    assert _clip_map(store.load())["one"].span.start == 25
    again = broker.handle(
        {
            "action": "resolve",
            "client_id": "b",
            "conflict_id": "conflict-1",
            "resolution": "discard",
        }
    )
    assert again["ok"] is False
    assert again["error"]["code"] == "resolution_error"

    # A stale non-overlapping batch auto-rebases only under policy=rebase.
    assert broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "operations": [_move(at=26)],
            "expected_revision": 2,
        }
    )["ok"] is True
    rebased = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "operations": [_place("two")],
            "expected_revision": 2,
            "policy": "rebase",
        }
    )
    assert rebased["ok"] is True
    assert rebased["status"] == "rebased"
    assert rebased["revision"] == 4
    assert rebased["base_revision"] == 3
    assert rebased["rebased_from"] == 2
    assert rebased["expected_revision"] == 2
    clips = _clip_map(store.load())
    assert clips["one"].span.start == 26
    assert "two" in clips
    assert [t.id for t in store.load().sequence("main").tracks if t.clips][0] == "V1"

    proposed = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "operations": [_move(at=27)],
            "expected_revision": 4,
        }
    )
    assert proposed["ok"] is True
    assert proposed["revision"] == 5
    stale_propose = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "operations": [_place("three", start=12, end=20)],
            "expected_revision": 4,
            "policy": "propose",
        }
    )
    assert stale_propose["ok"] is False
    assert stale_propose["error"]["code"] == "revision_conflict"
    propose_conflict = stale_propose["conflict"]
    assert propose_conflict["reason"] == "stale_revision"
    assert propose_conflict["overlapping_resources"] == []
    assert propose_conflict["projected"]["applicable"] is True
    transformed = broker.handle(
        {
            "action": "resolve",
            "client_id": "b",
            "conflict_id": propose_conflict["id"],
            "resolution": "transform",
            "operations": [_place("three", start=12, end=20)],
        }
    )
    assert transformed["ok"] is True
    assert transformed["status"] == "applied"
    assert transformed["revision"] == 6
    assert transformed["conflict"]["resolution"]["action"] == "transform"
    assert "three" in _clip_map(store.load())

    discarded_propose = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "operations": [_move(at=28)],
            "expected_revision": 5,
            "policy": "propose",
        }
    )
    assert discarded_propose["ok"] is False
    discard_id = discarded_propose["conflict"]["id"]
    discarded = broker.handle(
        {
            "action": "resolve",
            "client_id": "b",
            "conflict_id": discard_id,
            "resolution": "discard",
        }
    )
    assert discarded["ok"] is True
    assert discarded["status"] == "discarded"
    assert discarded["changed"] is False
    assert discarded["revision"] == 6
    assert discard_id not in {
        c["id"] for c in session.snapshot()["conflicts"] if c["status"] == "open"
    }
    snapshot_before = session.snapshot()
    revision_before = store.load().revision
    projected = broker.handle(
        {
            "action": "project",
            "operations": [_move(at=29)],
            "base_revision": revision_before,
        }
    )
    assert projected["ok"] is True
    assert projected["status"] == "projected"
    assert projected["applicable"] is True
    assert projected["projected"]["changed"] is True
    assert projected["conflict_resources"] == []
    assert store.load().revision == revision_before
    assert session.event_seq == snapshot_before["event_seq"]
    invalid_projected = broker.handle(
        {
            "action": "project",
            "operations": [_move(clip_id="ghost")],
        }
    )
    assert invalid_projected["ok"] is True
    assert invalid_projected["applicable"] is False
    assert invalid_projected["projected"]["error"]
    assert store.load().revision == revision_before

    all_conflicts = {c["id"]: c for c in session.snapshot()["conflicts"]}
    assert all_conflicts["conflict-1"]["status"] == "applied"
    assert all_conflicts[propose_conflict["id"]]["status"] == "applied"
    assert all_conflicts[discard_id]["status"] == "discarded"
    assert all(event["seq"] <= session.event_seq for event in session.events())
    assert any(
        event["kind"] == "operation_applied" and event["source"] == "rebase"
        for event in session.events()
    )


def test_locks_coordinate_edits_and_never_bypass_protected_ranges(tmp_path):
    store, session, broker, _ = _session(tmp_path, "protected")
    broker.handle({"action": "join", "client_id": "a"})
    broker.handle({"action": "join", "client_id": "b"})
    protected = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "expected_revision": 0,
            "operations": [
                {
                    "op": "protect",
                    "protection": {
                        "id": "keep",
                        "label": "locked region",
                        "span": {"start": 10, "end": 20},
                        "tracks": ["V1"],
                    },
                }
            ],
        }
    )
    assert protected["ok"] is True
    assert protected["revision"] == 1
    assert store.load().sequence("main").protected == (
        ProtectedRange(
            id="keep",
            label="locked region",
            span=FrameRange(start=10, end=20),
            tracks=("V1",),
        ),
    )

    lock = broker.handle(
        {
            "action": "lock",
            "client_id": "a",
            "track": "V1",
            "span": {"start": 20, "end": 30},
        }
    )
    assert lock["ok"] is True
    assert lock["protected_ids"] == []
    before = store.load()
    blocked = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "expected_revision": 1,
            "operations": [
                {
                    "op": "range",
                    "spans": [{"start": 22, "end": 25}],
                    "tracks": ["V1"],
                    "mode": "lift",
                }
            ],
        }
    )
    assert blocked["ok"] is False
    assert blocked["error"]["code"] == "lock_conflict"
    rejected = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "expected_revision": 1,
            "operations": [
                {
                    "op": "range",
                    "spans": [{"start": 12, "end": 15}],
                    "tracks": ["V1"],
                    "mode": "lift",
                }
            ],
        }
    )
    assert rejected["ok"] is False
    assert rejected["error"]["code"] == "operation_rejected"
    assert "Protected range keep" in rejected["error"]["message"]
    assert store.load() == before

    owner_edit = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "expected_revision": 1,
            "operations": [
                {
                    "op": "range",
                    "spans": [{"start": 22, "end": 25}],
                    "tracks": ["V1"],
                    "mode": "lift",
                }
            ],
        }
    )
    assert owner_edit["ok"] is True
    assert owner_edit["revision"] == 2
    pieces = [clip for clip in _clip_map(store.load()).values()]
    assert any(clip.span == FrameRange(start=10, end=22) for clip in pieces)
    assert store.load().sequence("main").protected[0].span == FrameRange(
        start=10, end=20
    )
    broker.handle(
        {"action": "unlock", "client_id": "a", "lock_id": "lock-1"}
    )

    after_edit = store.load()
    protected_attempt = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "expected_revision": 2,
            "operations": [
                {
                    "op": "range",
                    "spans": [{"start": 12, "end": 15}],
                    "tracks": ["V1"],
                    "mode": "lift",
                }
            ],
        }
    )
    assert protected_attempt["ok"] is False
    assert protected_attempt["error"]["code"] == "operation_rejected"
    assert "Protected range keep" in protected_attempt["error"]["message"]
    assert store.load() == after_edit
    assert store.load().revision == 2

    protected_lock = broker.handle(
        {
            "action": "lock",
            "client_id": "a",
            "track": "V1",
            "span": {"start": 10, "end": 15},
        }
    )
    assert protected_lock["ok"] is True
    assert protected_lock["protected_ids"] == ["keep"]
    owner_protected = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "expected_revision": 2,
            "operations": [
                {
                    "op": "range",
                    "spans": [{"start": 12, "end": 15}],
                    "tracks": ["V1"],
                    "mode": "lift",
                }
            ],
        }
    )
    assert owner_protected["ok"] is False
    assert owner_protected["error"]["code"] == "operation_rejected"
    assert store.load() == after_edit
    live_locks = session.locks()
    assert live_locks[0]["protected_ids"] == ["keep"]
    events = session.events()
    assert any(
        event["kind"] == "operation_rejected"
        and event["reason"] == "validation"
        for event in events
    )


def test_undo_redo_ownership_and_stale_history_checks(tmp_path):
    store, session, broker, _ = _session(tmp_path, "history")
    for client in ("a", "b"):
        broker.handle({"action": "join", "client_id": client})
    first = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "operations": [_move(at=20)],
            "expected_revision": 0,
        }
    )
    assert first["revision"] == 1
    second = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "operations": [_place("two")],
            "expected_revision": 1,
        }
    )
    assert second["revision"] == 2
    history = session.snapshot()["history"]
    assert [owner["client_id"] for owner in history["undo"]] == ["a", "b"]
    assert history["redo"] == []
    assert history["undo_depth"] == 2
    assert history["redo_depth"] == 0

    stale_undo = broker.handle(
        {
            "action": "undo",
            "client_id": "b",
            "expected_revision": 1,
        }
    )
    assert stale_undo["ok"] is False
    assert stale_undo["error"]["code"] == "revision_conflict"
    assert store.load().revision == 2
    assert "two" in _clip_map(store.load())

    undone = broker.handle(
        {"action": "undo", "client_id": "b", "expected_revision": 2}
    )
    assert undone["ok"] is True
    assert undone["status"] == "undone"
    assert undone["revision"] == 3
    assert undone["owner"]["client_id"] == "b"
    assert undone["undo_depth"] == 1
    assert undone["redo_depth"] == 1
    assert "two" not in _clip_map(store.load())
    redone = broker.handle(
        {"action": "redo", "client_id": "b", "expected_revision": 3}
    )
    assert redone["ok"] is True
    assert redone["status"] == "redone"
    assert redone["revision"] == 4
    assert redone["undo_depth"] == 2
    assert redone["redo_depth"] == 0
    assert "two" in _clip_map(store.load())

    denied_undo = broker.handle(
        {"action": "undo", "client_id": "a", "expected_revision": 4}
    )
    assert denied_undo["ok"] is False
    assert denied_undo["error"]["code"] == "ownership_conflict"
    assert denied_undo["error"]["details"]["owner"]["client_id"] == "b"
    forced = broker.handle(
        {
            "action": "undo",
            "client_id": "a",
            "expected_revision": 4,
            "force": True,
        }
    )
    assert forced["ok"] is True
    assert forced["status"] == "undone"
    assert forced["revision"] == 5
    assert forced["owner"]["client_id"] == "b"
    assert "two" not in _clip_map(store.load())
    denied_redo = broker.handle(
        {"action": "redo", "client_id": "a", "expected_revision": 5}
    )
    assert denied_redo["ok"] is False
    assert denied_redo["error"]["code"] == "ownership_conflict"
    redone_again = broker.handle(
        {"action": "redo", "client_id": "b", "expected_revision": 5}
    )
    assert redone_again["ok"] is True
    assert redone_again["revision"] == 6
    assert "two" in _clip_map(store.load())
    assert [owner["client_id"] for owner in session.snapshot()["history"]["undo"]] == [
        "a",
        "b",
    ]
    document = store.document()
    assert len(document.undo) == 2
    assert document.redo == ()
    kinds = [event["kind"] for event in session.events()]
    assert kinds.count("undo_applied") == 2
    assert kinds.count("redo_applied") == 2
    assert any(event["kind"] == "operation_rejected" for event in session.events())


def test_external_changes_leave_rejoin_and_failed_batches_preserve_timeline(tmp_path):
    store, session, broker, log_path = _session(tmp_path, "external")
    broker.handle({"action": "join", "client_id": "a"})
    broker.handle({"action": "join", "client_id": "b"})

    external = store.commit(Move(track="V1", clip_id="one", at=20), expected=0)
    assert external.revision == 1
    synced = session.snapshot()
    assert synced["revision"] == 1
    external_events = [
        event
        for event in session.events()
        if event["kind"] == "external_change"
    ]
    assert len(external_events) == 1
    assert external_events[0]["revision"] == 1
    assert "clip:one" in external_events[0]["resources"]

    stale = broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "operations": [_move(at=25)],
            "expected_revision": 0,
        }
    )
    assert stale["ok"] is False
    assert stale["conflict"]["reason"] == "resource_conflict"
    assert "clip:one" in stale["conflict"]["overlapping_resources"]
    resolved = broker.handle(
        {
            "action": "resolve",
            "client_id": "a",
            "conflict_id": stale["conflict"]["id"],
            "resolution": "apply",
        }
    )
    assert resolved["ok"] is True
    assert resolved["revision"] == 2

    before_failure = store.load()
    event_seq_before = session.event_seq
    failed = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "expected_revision": 2,
            "operations": [_move(at=30), _move(clip_id="ghost", at=0)],
        }
    )
    assert failed["ok"] is False
    assert failed["error"]["code"] == "operation_rejected"
    assert failed["error"]["details"]["reason"] == "validation"
    assert store.load() == before_failure
    assert store.load().revision == 2
    assert session.event_seq == event_seq_before + 1
    assert session.events()[-1]["kind"] == "operation_rejected"

    lock_failure = broker.handle(
        {
            "action": "lock",
            "client_id": "a",
            "track": "V1",
            "span": {"start": 25, "end": 35},
        }
    )
    assert lock_failure["ok"] is True
    locked_failure = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "expected_revision": 2,
            "operations": [_move(at=31)],
        }
    )
    assert locked_failure["ok"] is False
    assert locked_failure["error"]["code"] == "lock_conflict"
    assert store.load() == before_failure
    broker.handle({"action": "unlock", "client_id": "a", "track": "V1"})

    left = broker.handle({"action": "leave", "client_id": "a"})
    assert left["ok"] is True
    away = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "expected_revision": 2,
            "operations": [_place("two")],
        }
    )
    assert away["ok"] is True
    assert away["revision"] == 3
    rejoined = broker.handle(
        {
            "action": "rejoin",
            "client_id": "a",
            "after_seq": left["event_seq"],
        }
    )
    assert rejoined["ok"] is True
    replayed = rejoined["events"]
    assert replayed[0]["seq"] == left["event_seq"] + 1
    assert any(
        event["kind"] == "operation_applied" and event["revision"] == 3
        for event in replayed
    )
    assert rejoined["snapshot"]["project"]["revision"] == 3

    resumed = CollabSession(
        Store(store.path),
        session_id="external",
        log_path=log_path,
        root=tmp_path,
    )
    assert resumed.snapshot()["snapshot_digest"] == session.snapshot()["snapshot_digest"]
    json.dumps(session.snapshot(), allow_nan=False)


def test_branch_edit_reapply_conflict_promote_and_delete(tmp_path):
    store, session, broker, _ = _session(tmp_path, "branches")
    for client in ("a", "b"):
        broker.handle({"action": "join", "client_id": client})
    created = broker.handle(
        {
            "action": "create_branch",
            "client_id": "a",
            "name": "alt",
            "expected_revision": 0,
        }
    )
    assert created["ok"] is True
    assert created["base_revision"] == 0
    edited = broker.handle(
        {
            "action": "edit_branch",
            "client_id": "a",
            "name": "alt",
            "operations": [_move(at=20)],
        }
    )
    assert edited["ok"] is True
    assert edited["changed"] is True
    assert store.load().revision == 0
    assert _clip_map(store.load())["one"].span.start == 10
    stale_branch = broker.handle(
        {
            "action": "edit_branch",
            "client_id": "a",
            "name": "alt",
            "operations": [_move(at=21)],
            "expected_revision": 0,
        }
    )
    assert stale_branch["ok"] is False
    assert stale_branch["error"]["code"] == "revision_conflict"
    assert store.branch("alt").revision == edited["revision"]

    active = broker.handle(
        {
            "action": "submit",
            "client_id": "b",
            "operations": [_move(at=25)],
            "expected_revision": 0,
        }
    )
    assert active["ok"] is True
    assert active["revision"] == 1
    merge_conflict = broker.handle(
        {
            "action": "merge_branch",
            "client_id": "b",
            "name": "alt",
            "mode": "reapply",
            "expected_revision": 1,
        }
    )
    assert merge_conflict["ok"] is False
    assert merge_conflict["error"]["code"] == "revision_conflict"
    conflict = merge_conflict["conflict"]
    assert conflict["kind"] == "merge"
    assert conflict["branch"] == "alt"
    assert conflict["reason"] == "resource_conflict"
    assert conflict["projected"]["applicable"] is True
    assert store.load().revision == 1
    resolved = broker.handle(
        {
            "action": "resolve",
            "client_id": "b",
            "conflict_id": conflict["id"],
            "resolution": "apply",
        }
    )
    assert resolved["ok"] is True
    assert resolved["revision"] == 2
    assert _clip_map(store.load())["one"].span.start == 20
    assert "alt" in store.branches()

    # Clean branch reapply on a disjoint track auto-merges and removes branch.
    broker.handle(
        {
            "action": "create_branch",
            "client_id": "a",
            "name": "side",
            "expected_revision": 2,
        }
    )
    broker.handle(
        {
            "action": "edit_branch",
            "client_id": "a",
            "name": "side",
            "operations": [_place("sideclip")],
        }
    )
    broker.handle(
        {
            "action": "submit",
            "client_id": "a",
            "expected_revision": 2,
            "operations": [_move(at=26)],
        }
    )
    merged = broker.handle(
        {
            "action": "merge_branch",
            "client_id": "a",
            "name": "side",
            "mode": "reapply",
            "expected_revision": 3,
            "remove": True,
        }
    )
    assert merged["ok"] is True
    assert merged["status"] == "merged"
    assert merged["revision"] == 4
    assert merged["removed"] is True
    clips = _clip_map(store.load())
    assert clips["one"].span.start == 26
    assert "sideclip" in clips
    assert "side" not in store.branches()

    # Promote snapshots the branch directly; remove deletes it atomically.
    broker.handle(
        {
            "action": "create_branch",
            "client_id": "a",
            "name": "promo",
            "expected_revision": 4,
        }
    )
    broker.handle(
        {
            "action": "edit_branch",
            "client_id": "a",
            "name": "promo",
            "operations": [_move(at=28)],
        }
    )
    promoted = broker.handle(
        {
            "action": "merge_branch",
            "client_id": "a",
            "name": "promo",
            "mode": "promote",
            "expected_revision": 4,
            "remove": True,
        }
    )
    assert promoted["ok"] is True
    assert promoted["status"] == "promoted"
    assert promoted["revision"] == 5
    assert promoted["removed"] is True
    assert _clip_map(store.load())["one"].span.start == 28
    assert "promo" not in store.branches()

    broker.handle(
        {
            "action": "create_branch",
            "client_id": "a",
            "name": "discard-me",
            "expected_revision": 5,
        }
    )
    deleted = broker.handle(
        {"action": "delete_branch", "client_id": "a", "name": "discard-me"}
    )
    assert deleted["ok"] is True
    assert "discard-me" not in store.branches()
    assert broker.handle(
        {"action": "delete_branch", "client_id": "a", "name": "discard-me"}
    )["error"]["code"] == "operation_rejected"
    assert any(
        event["kind"] == "operation_applied"
        and event["source"] == "branch_merge"
        for event in session.events()
    )
    assert any(
        event["kind"] == "operation_applied"
        and event["source"] == "branch_promote"
        for event in session.events()
    )
    snapshot = session.snapshot()
    assert [branch["name"] for branch in snapshot["branches"]] == ["alt"]
    assert snapshot["branches"][0]["operations"]
    assert set(snapshot["conflicts"][0]) >= {"id", "status", "resolution"}


def test_file_broker_concurrent_requests_durable_replay_and_errors(tmp_path):
    store = Store(tmp_path / "shared.osc.json")
    store.create(_project())
    log_path = tmp_path / ".osc" / "collab" / "file-session.jsonl"
    first = FileCollabBroker(
        store.path, log_path, session_id="file-session", root=tmp_path
    )
    second = FileCollabBroker(
        store.path, log_path, session_id="file-session", root=tmp_path
    )
    assert first.handle({"action": "join", "client_id": "a", "user": "Alice"})["ok"]
    assert second.handle({"action": "join", "client_id": "b", "user": "Bob"})["ok"]
    assert first.lock is not second.lock

    barrier = threading.Barrier(2)
    results = {}
    errors = []

    def worker(name, broker, operations):
        try:
            barrier.wait(timeout=5)
            results[name] = broker.handle(
                {
                    "action": "submit",
                    "client_id": name,
                    "operations": operations,
                    "expected_revision": 0,
                }
            )
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    t1 = threading.Thread(
        target=worker, args=("a", first, [_move(at=22)]), daemon=True
    )
    t2 = threading.Thread(
        target=worker, args=("b", second, [_place("two")]), daemon=True
    )
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not errors
    assert set(results) == {"a", "b"}
    winners = [name for name, result in results.items() if result["ok"]]
    losers = [name for name, result in results.items() if not result["ok"]]
    assert len(winners) == 1
    assert len(losers) == 1
    losing = results[losers[0]]
    assert losing["error"]["code"] == "revision_conflict"
    assert store.load().revision == 1
    conflict = losing["conflict"]
    resolved = second.handle(
        {
            "action": "resolve",
            "client_id": conflict["client_id"],
            "conflict_id": conflict["id"],
            "resolution": "apply",
        }
    )
    assert resolved["ok"] is True
    assert resolved["revision"] == 2
    clips = _clip_map(store.load())
    assert clips["one"].span.start == 22
    assert "two" in clips

    rebuilt = FileCollabBroker(
        store.path, log_path, session_id="file-session", root=tmp_path
    )
    snap = rebuilt.handle({"action": "snapshot"})
    assert snap["ok"] is True
    assert snap["revision"] == 2
    assert snap["event_seq"] == len(rebuilt.events())
    assert [event["seq"] for event in rebuilt.events()] == list(
        range(1, len(rebuilt.events()) + 1)
    )
    assert any(
        event["kind"] == "operation_applied" and event["source"] == "rebase"
        for event in rebuilt.events()
    ) or any(
        event["kind"] == "operation_applied" and event["source"] == "reapply"
        for event in rebuilt.events()
    )
    fresh = CollabSession(
        Store(store.path),
        session_id="file-session",
        log_path=log_path,
        root=tmp_path,
    )
    assert fresh.snapshot()["snapshot_digest"] == snap["snapshot_digest"]

    assert rebuilt.handle("not an object")["error"]["code"] == "invalid_request"
    assert rebuilt.handle({"action": "nope"})["error"]["code"] == "invalid_request"
    assert rebuilt.handle(
        {"action": "submit", "client_id": "a", "operations": [_move(at=23)], "expected_revision": 2}
    )["ok"] is True
    assert rebuilt.handle(
        {"action": "submit", "client_id": "ghost", "operations": [_move(at=24)]}
    )["error"]["code"] == "client_error"
    assert rebuilt.handle(
        {"action": "submit", "client_id": "a", "operations": [{"op": "move"}]}
    )["error"]["code"] == "invalid_request"

    closed = rebuilt.handle({"action": "close"})
    assert closed["ok"] is True
    assert closed["closed"] is True
    assert rebuilt.handle(
        {"action": "submit", "client_id": "a", "operations": [_move(at=25)]}
    )["error"]["code"] == "session_closed"
    closed_snapshot = rebuilt.handle({"action": "snapshot"})
    assert closed_snapshot["ok"] is True
    assert closed_snapshot["closed"] is True
    assert closed_snapshot["revision"] == 3


def test_direct_session_api_errors_leave_timeline_untouched(tmp_path):
    store, session, broker, _ = _session(tmp_path, "direct")
    with pytest.raises(ClientError):
        session.submit("missing", [Move(track="V1", clip_id="one", at=20)])
    with pytest.raises(SessionClosedError):
        session.join("a")
        session.close("a")
        session.submit("a", [Move(track="V1", clip_id="one", at=20)])
    assert store.load().revision == 0
    assert _clip_map(store.load())["one"].span.start == 10

    store2 = Store(tmp_path / "direct2.osc.json")
    store2.create(_project())
    session2 = CollabSession(store2, session_id="direct2", root=tmp_path)
    session2.join("a")
    session2.join("b")
    with pytest.raises(LockConflictError):
        session2.acquire_lock("a", "V1", span=FrameRange(start=10, end=20))
        session2.submit("b", [Move(track="V1", clip_id="one", at=20)])
    with pytest.raises(OperationRejectedError):
        session2.submit(
            "a",
            [
                Move(track="V1", clip_id="one", at=20),
                Move(track="V1", clip_id="ghost", at=0),
            ],
            expected_revision=0,
        )
    assert store2.load().revision == 0
    with pytest.raises(RevisionConflictError):
        session2.submit(
            "b", [Place(track="V2", clip=_place()["clip"])], expected_revision=9
        )
    with pytest.raises(OwnershipConflictError):
        session2.release_lock("b", lock_id="lock-1")
    assert session2.acquire_lock("a", "V1", span=FrameRange(start=10, end=20))[
        "reused"
    ] is True
