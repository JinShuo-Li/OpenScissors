import array
import shutil
import subprocess
from fractions import Fraction

import numpy as np
import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.captions import Cue
from openscissors.edit import (
    AddTrack,
    Captions,
    Crossfade,
    GroupTransitionEdit,
    Place,
    Register,
    apply,
)
from openscissors.media import probe, render
from openscissors.model import GroupTransition
from openscissors.segmented import partition

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


def ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])


def colors(path):
    import av

    result = []
    with av.open(str(path)) as container:
        for frame in container.decode(video=0):
            r, _, b = frame.to_ndarray(format="rgb24")[0, 0][:3]
            result.append("R" if r > 180 else "B" if b > 180 else "_")
    return "".join(result)


def raw(path):
    import av

    chunks = []
    with av.open(str(path)) as container:
        for frame in container.decode(video=0):
            chunks.append(frame.to_ndarray(format="rgb24").tobytes())
    return np.frombuffer(b"".join(chunks), dtype=np.uint8).astype(np.int16)


def pcm(path):
    import av

    chunks = []
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1).tobytes())
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1).tobytes())
    return array.array("h", b"".join(chunks))


def count(path):
    import av

    with av.open(str(path)) as file:
        video = file.streams.video[0]
        return video.frames, video.average_rate


@pytest.fixture
def hybrid(tmp_path):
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
        Place(track="V1", clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 24}}),
        Place(
            track="V1",
            clip={
                "id": "tail",
                "asset": "blue",
                "span": {"start": 24, "end": 48},
                "source_in": "1/2",
                "picture": {"grade": {"exposure": 1}},
            },
        ),
        Place(
            track="A1",
            clip={"id": "voice-a", "asset": "red", "span": {"start": 0, "end": 24}},
        ),
        Place(
            track="A1",
            clip={"id": "voice-b", "asset": "blue", "span": {"start": 24, "end": 48}},
        ),
    )


def test_hybrid_segments_match_full_compositor(hybrid, tmp_path):
    full = tmp_path / "full.mp4"
    hybrid_path = tmp_path / "hybrid.mp4"
    segments = partition(hybrid, hybrid.sequence("main"), FrameRange(start=0, end=48), tmp_path)
    assert [(s.start, s.end, s.native) for s in segments] == [(0, 24, True), (24, 48, False)]
    stats = {}
    render(hybrid, "main", full, root=tmp_path, segmented=False)
    render(hybrid, "main", hybrid_path, root=tmp_path, stats=stats)
    assert stats["mode"] == "segmented"
    assert [(s["span"]["start"], s["span"]["end"], s["native"]) for s in stats["segments"]] == [
        (0, 24, True),
        (24, 48, False),
    ]
    assert colors(hybrid_path) == "R" * 24 + "B" * 24
    assert count(hybrid_path) == (48, 24)
    assert count(full) == (48, 24)
    a, b = raw(hybrid_path), raw(full)
    assert a.shape == b.shape
    assert float(np.mean(np.abs(a - b))) < 8
    ha, hb = pcm(hybrid_path), pcm(full)
    assert len(ha) == len(hb) and len(ha) >= 48 * 2000
    assert float(np.mean(np.abs(np.array(ha) - np.array(hb)))) < 400
    window = (48000 - 2000) / 48000
    first = sum(ha[j] <= 0 < ha[j + 1] for j in range(1000, 48000 - 1000))
    second = sum(ha[j] <= 0 < ha[j + 1] for j in range(48000 + 1000, 96000 - 1000))
    assert first == pytest.approx(440 * window, abs=3)
    assert second == pytest.approx(880 * window, abs=3)


def test_partial_fractional_rate_hybrid_matches_full(tmp_path):
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps="30000/1001")])
    for name in ("red", "blue"):
        path = tmp_path / f"{name}-ntsc.mkv"
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={name}:s=64x48:r=30000/1001:d=2",
            "-c:v",
            "ffv1",
            path,
        )
        p = apply(p, Register(asset=probe(name, path)))
    tone = tmp_path / "tone.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=2",
        "-c:a",
        "pcm_s16le",
        tone,
    )
    p = apply(p, Register(asset=probe("tone", tone)))
    p = apply(
        p,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(track="V1", clip={"id": "head", "asset": "red", "span": {"start": 0, "end": 15}}),
        Place(
            track="V1",
            clip={
                "id": "tail",
                "asset": "blue",
                "span": {"start": 15, "end": 29},
                "picture": {"grade": {"contrast": 1.2}},
            },
        ),
        Place(
            track="A1",
            clip={"id": "voice", "asset": "tone", "span": {"start": 0, "end": 29}},
        ),
    )
    window = FrameRange(start=3, end=25)
    full = tmp_path / "full.mp4"
    hybrid_path = tmp_path / "hybrid.mp4"
    stats = {}
    render(p, "main", full, root=tmp_path, window=window, segmented=False)
    render(p, "main", hybrid_path, root=tmp_path, window=window, stats=stats)
    assert stats["mode"] == "segmented"
    assert [s["native"] for s in stats["segments"]] == [True, False]
    assert count(hybrid_path) == (22, Fraction(30000, 1001))
    assert colors(hybrid_path) == "R" * 12 + "B" * 10
    import av

    with av.open(str(hybrid_path)) as file:
        video = file.streams.video[0]
        assert abs(video.duration * video.time_base - 22 * 1001 / 30000) < 0.0005
    ha, hb = pcm(hybrid_path), pcm(full)
    assert len(ha) == len(hb)
    assert float(np.mean(np.abs(np.array(ha) - np.array(hb)))) < 500
    a, b = raw(hybrid_path), raw(full)
    assert float(np.mean(np.abs(a - b))) < 8


def test_transition_captions_and_explicit_fallback(hybrid, tmp_path):
    p = apply(
        hybrid,
        Crossfade(
            track="V1",
            clip_id="tail",
            value={"kind": "dissolve", "frames": 8},
        ),
    )
    p = apply(
        p,
        Captions(sequence="main", cues=(Cue(span={"start": 6, "end": 18}, text="Hello"),)),
    )
    full = tmp_path / "full.mp4"
    hybrid_path = tmp_path / "hybrid.mp4"
    preview = tmp_path / "preview.mp4"
    stats = {}
    render(p, "main", full, root=tmp_path, segmented=False)
    render(p, "main", hybrid_path, root=tmp_path, stats=stats)
    assert stats["mode"] == "segmented"
    assert any(s["native"] for s in stats["segments"]) and any(
        not s["native"] for s in stats["segments"]
    )
    assert count(hybrid_path) == (48, 24)
    assert count(full) == (48, 24)
    a, b = raw(hybrid_path), raw(full)
    assert a.shape == b.shape
    assert float(np.mean(np.abs(a - b))) < 20
    ha, hb = pcm(hybrid_path), pcm(full)
    assert len(ha) == len(hb) and len(ha) >= 96000
    assert float(np.mean(np.abs(np.array(ha) - np.array(hb)))) < 500
    # Explicit segmented on a preview falls back to the regular preview cache.
    stats.clear()
    render(
        p,
        "main",
        preview,
        root=tmp_path,
        preview=True,
        segmented=True,
        stats=stats,
    )
    assert "segments" not in stats and "hits" in stats
    assert count(preview) == (48, 24)


def test_all_software_auto_stays_on_regular_path(tmp_path):
    source = tmp_path / "red.mkv"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=64x48:r=24:d=2", "-c:v", "ffv1", source)
    p = apply(
        Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)]),
        Register(asset=probe("red", source)),
        AddTrack(track="V1", kind="video"),
        Place(
            track="V1",
            clip={
                "id": "only",
                "asset": "red",
                "span": {"start": 0, "end": 24},
                "picture": {"grade": {"exposure": 1}},
            },
        ),
    )
    stats = {}
    path = tmp_path / "graded.mp4"
    render(p, "main", path, root=tmp_path, stats=stats)
    assert "segments" not in stats
    assert colors(path) == "R" * 24


def test_segmented_benchmark_reports_counts_offsets_images_and_throughput(tmp_path):
    import sys
    from pathlib import Path as FilePath

    sys.path.insert(0, str(FilePath(__file__).resolve().parent.parent / "examples"))
    import benchmark_segmented

    report = benchmark_segmented.benchmark(tmp_path / "bench", width=64, height=48)
    assert report["kind"] == "synthetic"
    assert report["frames"] == 96
    assert [segment["native"] for segment in report["segments"]] == [
        True,
        False,
        True,
        True,
    ]
    assert report["segmented"]["native_frames"] == 72
    assert report["segmented"]["software_frames"] == 24
    assert report["full_compositor"]["ms"] > 0 and report["segmented"]["ms"] > 0
    assert report["full_compositor"]["fps"] > 0 and report["segmented"]["fps"] > 0
    assert report["speedup"] > 0
    comparison = report["comparison"]
    assert comparison["frame_count"] == {"full": 96, "segmented": 96, "match": True}
    assert comparison["image_mean_abs_diff"] < 10
    assert comparison["audio_lag_samples"] == 0
    assert comparison["audio_samples"]["full"] >= 96 * 2000
    assert comparison["audio_mean_abs_diff"] < 500


def test_group_transition_windows_force_software_segments(hybrid, tmp_path):
    project = apply(
        Project(
            assets=hybrid.assets,
            sequences=[Sequence(id="main", width=64, height=48, fps=24)],
        ),
        AddTrack(track="V1", kind="video"),
        Place(track="V1", clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 24}}),
        Place(
            track="V1",
            clip={
                "id": "tail",
                "asset": "blue",
                "span": {"start": 24, "end": 48},
                "source_in": "1/2",
            },
        ),
        GroupTransitionEdit(
            transition=GroupTransition(
                id="cut",
                at=24,
                transition={"kind": "dissolve", "frames": 8},
                outgoing=("V1",),
                incoming=("V1",),
            )
        ),
    )
    segments = partition(
        project, project.sequence("main"), FrameRange(start=0, end=48), tmp_path
    )
    assert [(s.start, s.end, s.native) for s in segments] == [
        (0, 20, True),
        (20, 24, False),
        (24, 28, False),
        (28, 48, True),
    ]
    full = tmp_path / "group-full.mp4"
    stored = tmp_path / "group-hybrid.mp4"
    stats = {}
    render(project, "main", full, root=tmp_path, segmented=False)
    render(project, "main", stored, root=tmp_path, stats=stats)
    assert stats["mode"] == "segmented"
    assert count(stored) == (48, 24)
    a, b = raw(stored), raw(full)
    assert a.shape == b.shape
    assert float(np.mean(np.abs(a - b))) < 8
