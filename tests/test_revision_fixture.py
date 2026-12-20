import hashlib
import json
import math
import shutil
import sys
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from openscissors import FrameRange, Project, cost, edit
from openscissors.store import ConflictError, Store
from openscissors.video import frames

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES))


@pytest.fixture(scope="module")
def fixture(tmp_path_factory):
    import revision_fixture as rf

    root = tmp_path_factory.mktemp("revision-fixture")
    report = rf.save_revisions(root)
    return rf, root, report


def _clip(project, track_id, clip_id):
    track = next(track for track in project.sequence("main").tracks if track.id == track_id)
    return next(clip for clip in track.clips if clip.id == clip_id)


def _frame(project, root, number):
    window = FrameRange(start=number, end=number + 1)
    return next(frames(project, project.sequence("main"), window, root))


def test_media_generation_is_deterministic_and_external(fixture):
    rf, root, report = fixture
    assert report["fixture"] == rf.FIXTURE_ID
    assert report["label"] == "synthetic"
    assert report["noop_matches_original"] is True
    reference = report["external_reference"]
    assert reference == rf.REAL_FILM
    assert reference["included"] is False
    assert len(reference["sha256"]) == 64
    manifest = report["media"]
    assert manifest["frames"] == 960
    assert manifest["samples"] == 1_536_000
    assert manifest["resolution"] == [640, 360]
    assert manifest["proxy_resolution"] == [320, 180]
    assert manifest["score"] == {
        "channels": 2,
        "sample_rate": 48000,
        "frames": 1_536_000,
        "duration": 32.0,
    }
    aerial = manifest["files"]["aerial.mp4"]["video"]
    assert aerial == {
        "codec": "h264",
        "width": 640,
        "height": 360,
        "fps": "30/1",
        "frames": 960,
        "duration": 32.0,
    }
    proxy = manifest["files"]["aerial-proxy.mp4"]["video"]
    assert (proxy["width"], proxy["height"], proxy["frames"]) == (320, 180, 960)
    for name, entry in manifest["files"].items():
        path = root / "media" / name
        assert path.is_file(), name
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == entry["sha256"]
    for name in rf.REVISION_NAMES:
        text = rf.revision_path(root, name).read_text()
        assert str(root) not in text, name


def test_named_revisions_have_declared_spans_and_scope(fixture):
    rf, root, report = fixture
    projects = {name: rf.load_revision(root, name) for name in rf.REVISION_NAMES}
    expected_revisions = {
        "original": 0,
        "repair": 1,
        "brush-title": 1,
        "audio-only": 1,
        "noop": 0,
    }
    for name, revision in expected_revisions.items():
        assert projects[name].revision == revision, name
    original = projects["original"]
    assert next(t for t in original.sequence("main").tracks if t.id == "Repair").clips == ()

    repair = _clip(projects["repair"], "Repair", "repair-patch")
    assert (repair.span.start, repair.span.end) == rf.REPAIR_WINDOW
    assert repair.asset == "aerial"
    assert repair.source_in == Fraction(rf.REPAIR_WINDOW[1], rf.FPS)
    mask = repair.picture.mask
    assert mask.shape == "rectangle"
    assert mask.action == "clip"
    assert (mask.x, mask.y, mask.width, mask.height) == (
        rf.REPAIR_MASK["x"],
        rf.REPAIR_MASK["y"],
        rf.REPAIR_MASK["width"],
        rf.REPAIR_MASK["height"],
    )
    assert mask.feather == rf.REPAIR_MASK["feather"]
    assert [(key.channel, key.frame, key.value) for key in repair.picture.keys] == [
        ("opacity", 0, 1.0),
        ("opacity", rf.REPAIR_WINDOW[1] - rf.REPAIR_WINDOW[0] - 1, 1.0),
    ]

    for clip_id, span in (
        ("brush-opening", rf.TITLE_WINDOWS[0]),
        ("brush-closing", rf.TITLE_WINDOWS[1]),
    ):
        original_clip = _clip(original, "Brush", clip_id)
        swapped = _clip(projects["brush-title"], "Brush", clip_id)
        assert original_clip.asset == "title-art"
        assert (swapped.span.start, swapped.span.end) == span
        assert swapped.asset == "title-brush"
        assert swapped.source_in == 0
        assert swapped.picture == original_clip.picture
        assert swapped.mix == original_clip.mix
    manifest = report["media"]["files"]
    assert original.asset("title-art").path == "media/title-original.png"
    assert projects["brush-title"].asset("title-brush").path == "media/title-brush.png"
    assert (
        projects["brush-title"].asset("title-brush").info.fingerprint
        == manifest["title-brush.png"]["sha256"]
    )

    original_mix = _clip(original, "Score", "score").mix
    audio_mix = _clip(projects["audio-only"], "Score", "score").mix
    assert audio_mix.gain_keys == rf.audio_revision_mix().gain_keys
    assert audio_mix.gain_keys != original_mix.gain_keys
    assert audio_mix.fade_out == 24
    for track in original.sequence("main").tracks:
        if track.id != "Score":
            changed = next(t for t in projects["audio-only"].sequence("main").tracks if t.id == track.id)
            assert changed == track

    original_path = rf.revision_path(root, "original")
    noop_path = rf.revision_path(root, "noop")
    assert noop_path.read_bytes() == original_path.read_bytes()
    noop_doc = Store(noop_path).document()
    assert noop_doc.current == original
    assert noop_doc.undo == () and noop_doc.redo == ()


def test_frame_sample_and_timeline_invariants(fixture):
    rf, root, _ = fixture
    original = rf.load_revision(root, "original")
    sequence = original.sequence("main")
    assert (sequence.width, sequence.height) == (rf.WIDTH, rf.HEIGHT)
    assert (sequence.fps, sequence.sample_rate) == (rf.FPS, rf.SAMPLE_RATE)
    assert sequence.duration_frames == 960
    assert sequence.sample_at(0) == 0
    assert sequence.sample_at(sequence.duration_frames) == 1_536_000
    boundaries = rf.timeline_boundaries(original)
    assert boundaries["fps"] == "30"
    assert boundaries["duration_frames"] == 960
    assert boundaries["sample_at_end"] == 1_536_000
    shots = boundaries["tracks"]["Picture"]
    assert [(clip["id"], clip["start"], clip["end"]) for clip in shots] == [
        (name, start, end) for name, start, end in rf.SHOTS
    ]
    assert shots[0]["start"] == 0 and shots[-1]["end"] == 960
    for left, right in zip(shots, shots[1:], strict=False):
        assert left["end"] == right["start"]
    panels = [
        (clip["id"], clip["start"], clip["end"])
        for track in ("Left", "Center", "Right")
        for clip in boundaries["tracks"][track]
    ]
    assert panels == [
        ("panel-left", 288, 384),
        ("panel-center", 312, 384),
        ("panel-right", 336, 384),
    ]
    assert [(c["start"], c["end"]) for c in boundaries["tracks"]["Brush"]] == [
        (0, 96),
        (864, 960),
    ]
    assert [(c["start"], c["end"]) for c in boundaries["tracks"]["Titles"]] == [
        (0, 96),
        (864, 960),
    ]
    assert [(c["start"], c["end"]) for c in boundaries["tracks"]["Score"]] == [(0, 960)]
    assert [(m["id"], m["at"]) for m in boundaries["markers"]] == [
        (f"bar-{index + 1}", index * 96) for index in range(10)
    ]
    cues = boundaries["cues"]
    assert len(cues) == 6
    assert {cue["style"] for cue in cues} == {"English", "Chinese"}
    assert len({(cue["start"], cue["end"]) for cue in cues}) == 3
    assert Project.model_validate_json(original.model_dump_json()) == original
    for name in rf.REVISION_NAMES:
        revised = rf.load_revision(root, name)
        assert rf.boundary_mismatches(original, revised) == [], name


def test_source_identities_and_fingerprints_are_preserved(fixture):
    rf, root, report = fixture
    original = rf.load_revision(root, "original")
    manifest = report["media"]["files"]
    identities = rf.asset_identities(original)
    assert set(identities) == {
        "aerial",
        "score",
        "title-art",
        "ink-shade",
        "title-card-opening",
        "title-card-closing",
    }
    for asset_id in ("aerial", "score", "title-art"):
        asset = original.asset(asset_id)
        assert asset.path.startswith("media/")
        assert asset.info.fingerprint == manifest[Path(asset.path).name]["sha256"]
    assert original.asset("aerial").proxy == "media/aerial-proxy.mp4"
    for name in rf.REVISION_NAMES:
        revised = rf.load_revision(root, name)
        assert (
            rf.source_identity_mismatches(
                original, revised, allowed_added=rf.REVISION_ADDED_ASSETS[name]
            )
            == []
        ), name
        if name == "brush-title":
            added = revised.asset("title-brush")
            assert added.kind == "image"
            assert added.info.fingerprint == manifest["title-brush.png"]["sha256"]
            assert set(rf.asset_identities(revised)) == set(identities) | {"title-brush"}
        else:
            assert rf.asset_identities(revised) == identities


def test_manual_overrides_unrelated_tracks_and_undo_redo(fixture, tmp_path):
    rf, root, _ = fixture
    original = rf.load_revision(root, "original")
    assert len(rf.override_mismatches(original)) == 2
    overridden = edit.apply(original, *rf.manual_override_operations(), root=root)
    assert overridden.revision == 1
    assert rf.override_mismatches(overridden) == []
    for name in rf.REVISION_NAMES:
        revised = edit.apply(overridden, *rf.revision_operations(root, name), root=root)
        assert rf.override_mismatches(revised) == [], name
        assert (
            rf.unrelated_track_mismatches(
                overridden, revised, rf.REVISION_CHANGED_TRACKS[name]
            )
            == []
        ), name
        assert (
            rf.source_identity_mismatches(
                overridden, revised, allowed_added=rf.REVISION_ADDED_ASSETS[name]
            )
            == []
        ), name
        assert rf.boundary_mismatches(overridden, revised) == [], name

    work = tmp_path / "store"
    shutil.copytree(root / "media", work / "media")
    store = Store(work / "project.osc.json")
    assert store.create(original) == original
    p1 = store.commit(*rf.manual_override_operations())
    p2 = store.commit(*rf.revision_operations(work, "repair"))
    p3 = store.commit(*rf.revision_operations(work, "brush-title"))
    assert [p.revision for p in (p1, p2, p3)] == [1, 2, 3]
    document = store.document()
    assert [p.revision for p in document.undo] == [0, 1, 2]
    assert document.redo == ()
    assert rf.override_mismatches(p3) == []
    with pytest.raises(ConflictError):
        store.commit(expected=2)

    undo_brush = store.undo()
    assert undo_brush.revision == 4
    assert _clip(undo_brush, "Brush", "brush-opening").asset == "title-art"
    assert _clip(undo_brush, "Repair", "repair-patch").span == FrameRange(start=768, end=840)
    assert rf.override_mismatches(undo_brush) == []
    undo_repair = store.undo()
    assert undo_repair.revision == 5
    assert next(t for t in undo_repair.sequence("main").tracks if t.id == "Repair").clips == ()
    assert rf.override_mismatches(undo_repair) == []
    redo_repair = store.redo()
    assert redo_repair.revision == 6
    assert (_clip(redo_repair, "Repair", "repair-patch").span.start) == 768
    redo_brush = store.redo()
    assert redo_brush.revision == 7
    assert _clip(redo_brush, "Brush", "brush-opening").asset == "title-brush"
    assert rf.override_mismatches(redo_brush) == []
    before = store.document()
    assert store.commit().revision == before.current.revision
    after = store.document()
    assert after.current == before.current and after.undo == before.undo
    assert Store(work / "project.osc.json").load().revision == 7


def test_save_load_roundtrip_is_deterministic(fixture, tmp_path):
    rf, root, _ = fixture
    depths = {"original": 0, "repair": 1, "brush-title": 1, "audio-only": 1, "noop": 0}
    for name in rf.REVISION_NAMES:
        path = rf.revision_path(root, name)
        stored = json.loads(path.read_text())
        project = Store(path).load()
        assert stored["current"] == json.loads(project.model_dump_json())
        assert len(stored["undo"]) == depths[name], name
        assert stored["redo"] == []
        assert Project.model_validate_json(project.model_dump_json()) == project
        assert Store(path).load().model_dump_json() == project.model_dump_json()
        fresh = tmp_path / f"{name}-fresh.osc.json"
        Store(fresh).create(project)
        fresh_doc = json.loads(fresh.read_text())
        assert fresh_doc["current"] == stored["current"]
        assert fresh_doc["undo"] == [] and fresh_doc["redo"] == []
    with pytest.raises(FileExistsError):
        rf.save_revisions(root)


def test_small_window_render_differences_and_change_reports(fixture):
    rf, root, _ = fixture
    projects = {name: rf.load_revision(root, name) for name in rf.REVISION_NAMES}
    original = projects["original"]

    original_760 = _frame(original, root, 760)
    repair_760 = _frame(projects["repair"], root, 760)
    assert repair_760 == original_760

    original_800 = _frame(original, root, 800)
    repair_800 = _frame(projects["repair"], root, 800)
    assert repair_800 != original_800
    a = np.frombuffer(original_800, dtype=np.uint8).reshape(rf.HEIGHT, rf.WIDTH, 3)
    b = np.frombuffer(repair_800, dtype=np.uint8).reshape(rf.HEIGHT, rf.WIDTH, 3)
    changed = np.any(a != b, axis=2)
    ys, xs = np.nonzero(changed)
    assert changed.sum() > 1000
    mask = _clip(projects["repair"], "Repair", "repair-patch").picture.mask
    x0 = int((mask.x - mask.width / 2) * rf.WIDTH)
    x1 = math.ceil((mask.x + mask.width / 2) * rf.WIDTH)
    y0 = int((mask.y - mask.height / 2) * rf.HEIGHT)
    y1 = math.ceil((mask.y + mask.height / 2) * rf.HEIGHT)
    margin = math.ceil(3 * mask.feather * min(rf.HEIGHT, rf.WIDTH) / 4) + 1
    assert xs.min() >= x0 - margin and xs.max() <= x1 + margin
    assert ys.min() >= y0 - margin and ys.max() <= y1 + margin

    original_48 = _frame(original, root, 48)
    original_300 = _frame(original, root, 300)
    original_912 = _frame(original, root, 912)
    assert _frame(projects["brush-title"], root, 48) != original_48
    assert _frame(projects["brush-title"], root, 300) == original_300
    assert _frame(projects["brush-title"], root, 912) != original_912
    assert _frame(projects["audio-only"], root, 800) == original_800
    assert _frame(projects["noop"], root, 800) == original_800

    for name in rf.REVISION_NAMES:
        report = cost.change_report(original, projects[name], root)
        windows = rf.DEPENDENCY_WINDOWS[name]
        if windows["video"]:
            for start, end in windows["video"]:
                assert any(
                    span["start"] <= start and end <= span["end"]
                    for span in report["video"]["changed_spans"]
                ), (name, start, end)
        else:
            assert report["video"]["changed_spans"] == []
            assert report["video"]["changed_frames"] == 0
        assert report["audio"]["changed"] is windows["audio"]
        if name == "audio-only":
            assert report["delivery"]["visual_changed_frames"] == 0
        if name in ("original", "noop"):
            assert report["changed"] is False
            assert report["delivery"]["requires_encode"] is False
        else:
            assert report["changed"] is True
