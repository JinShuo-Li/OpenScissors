import json
import shutil

import pytest

from openscissors import Project, Sequence
from openscissors.captions import Cue
from openscissors.cost import change_report
from openscissors.edit import AddTrack, Captions, Mixdown, Place, Register, Visual, apply
from openscissors.effects import Grade, Picture
from openscissors.media import probe, render
from openscissors.sound import Mix
from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


@pytest.fixture
def long_cut(tmp_path):
    import subprocess

    def ffmpeg(*args):
        return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])

    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, hz in [("red", 440), ("blue", 880)]:
        path = tmp_path / f"{name}.mkv"
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={name}:s=64x48:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate=48000:duration=2",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            path,
        )
        p = apply(p, Register(asset=probe(name, path)))
    return apply(
        p,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(track="V1", clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 48}}),
        Place(
            track="V1",
            clip={
                "id": "repeat",
                "asset": "red",
                "span": {"start": 48, "end": 96},
            },
        ),
        Place(
            track="A1",
            clip={"id": "voice-a", "asset": "red", "span": {"start": 0, "end": 48}},
        ),
        Place(
            track="A1",
            clip={"id": "voice-b", "asset": "red", "span": {"start": 48, "end": 96}},
        ),
    )


def test_one_caption_change_reports_span_and_keeps_frame_cache(long_cut, tmp_path):
    before = apply(
        long_cut,
        Captions(sequence="main", cues=(Cue(span={"start": 18, "end": 30}, text="Hello"),)),
    )
    preview = tmp_path / "before.mp4"
    render(before, "main", preview, root=tmp_path, preview=True)
    after = apply(
        before,
        Captions(sequence="main", cues=(Cue(span={"start": 18, "end": 30}, text="Hallo"),)),
    )
    report = change_report(before, after, tmp_path)
    assert report["window"] == {"start": 0, "end": 96, "frames": 96, "seconds": 4.0}
    assert report["video"]["changed_spans"] == []
    assert report["video"]["changed_frames"] == 0
    assert report["video"]["cache"]["hit_regions"] == 2
    assert report["video"]["cache"]["miss_regions"] == 0
    assert report["video"]["cache"]["hit_frames"] == 96
    assert report["video"]["cache"]["hit_bytes"] > 0
    assert report["captions"]["changed"] is True
    assert report["captions"]["added"] == 1 and report["captions"]["removed"] == 1
    assert report["captions"]["changed_spans"] == [{"start": 18, "end": 30, "frames": 12}]
    assert report["captions"]["changed_frames"] == 12
    assert report["audio"] == {"changed": False, "reencode_frames": 0, "reencode_samples": 0}
    assert report["delivery"]["visual_changed_spans"] == [
        {"start": 18, "end": 30, "frames": 12}
    ]
    assert report["delivery"]["visual_changed_frames"] == 12
    assert report["delivery"]["visual_unchanged_frames"] == 84
    assert report["delivery"]["requires_encode"] is True
    assert report["changed"] is True
    assert report == change_report(before, after, tmp_path)
    stats = {}
    after_preview = tmp_path / "after.mp4"
    render(after, "main", after_preview, root=tmp_path, preview=True, stats=stats)
    assert stats["hits"] == 2 and stats["misses"] == 0


def test_picture_change_rerenders_only_changed_region(long_cut, tmp_path):
    preview = tmp_path / "before.mp4"
    render(long_cut, "main", preview, root=tmp_path, preview=True)
    after = apply(
        long_cut,
        Visual(
            track="V1",
            clip_id="base",
            settings=Picture(grade=Grade(exposure=0.5)),
        ),
    )
    report = change_report(long_cut, after, tmp_path)
    assert report["video"]["changed_spans"] == [
        {"start": 0, "end": 48, "frames": 48}
    ]
    assert report["video"]["cache"]["hit_regions"] == 1
    assert report["video"]["cache"]["miss_regions"] == 1
    assert report["video"]["cache"]["hit_frames"] == 48
    assert report["video"]["cache"]["miss_frames"] == 48
    assert report["captions"]["changed"] is False
    assert report["delivery"]["visual_changed_frames"] == 48
    assert report["delivery"]["visual_unchanged_frames"] == 48
    stats = {}
    render(after, "main", tmp_path / "after.mp4", root=tmp_path, preview=True, stats=stats)
    assert stats == {"hits": 1, "misses": 1}
    assert change_report(long_cut, long_cut, tmp_path)["changed"] is False


def test_audio_change_reports_continuous_reencode_window(long_cut, tmp_path):
    after = apply(long_cut, Mixdown(sequence="main", settings=Mix(gain_db=-3)))
    report = change_report(long_cut, after, tmp_path)
    assert report["audio"] == {
        "changed": True,
        "reencode_frames": 96,
        "reencode_samples": 192000,
    }
    assert report["video"]["changed_spans"] == []
    assert report["delivery"]["requires_encode"] is True
    partial = change_report(long_cut, after, tmp_path, window={"start": 12, "end": 36})
    assert partial["window"]["frames"] == 24
    assert partial["audio"]["reencode_frames"] == 24
    assert partial["audio"]["reencode_samples"] == 48000
    with pytest.raises(ValueError, match="empty"):
        empty = Sequence(id="main")
        change_report(
            Project(sequences=[empty]),
            Project(sequences=[empty]),
            tmp_path,
        )


def test_cost_cli_between_archive_and_current(long_cut, tmp_path, capsys, monkeypatch):
    from openscissors.cli import main

    store = Store(tmp_path / "cut.osc.json")
    store.create(long_cut)
    render(long_cut, "main", tmp_path / "seed.mp4", root=tmp_path, preview=True)
    captions = Captions(
        sequence="main", cues=(Cue(span={"start": 18, "end": 30}, text="Hello"),)
    )
    before = store.commit(captions)
    store.commit(
        Captions(
            sequence="main",
            cues=(Cue(span={"start": 18, "end": 30}, text="Hallo"),),
        )
    )
    monkeypatch.chdir(tmp_path)
    label = f"rev:{before.revision}"
    assert main(["-p", str(store.path), "cost", label, "current"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["before"] == label and report["after"] == "current"
    assert report["captions"]["changed_spans"] == [{"start": 18, "end": 30, "frames": 12}]
    assert report["video"]["cache"]["hit_regions"] == 2
    assert report["delivery"]["requires_encode"] is True
    assert main(["-p", str(store.path), "cost", label, "current", "--range", "0", "48"]) == 0
    partial = json.loads(capsys.readouterr().out)
    assert partial["window"]["frames"] == 48
