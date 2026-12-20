import asyncio
import json
import shutil
import subprocess
import sys
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from openscissors import Asset, Clip, FrameRange, Project, Sequence, Track
from openscissors.analysis import analyze_asset, import_observations
from openscissors.edit import (
    AnalysisEdit,
    ObservationEdit,
    Register,
    Replace,
    UpdateAsset,
    apply,
)
from openscissors.media import probe
from openscissors.model import Observation
from openscissors.observations import (
    locate_observation,
    occurrences,
    query_observations,
    timeline_observations,
)
from openscissors.store import Store

HAS_FFMPEG = all(shutil.which(t) for t in ("ffmpeg", "ffprobe"))


def _media_project(*, tracks=()):
    return Project(
        assets=[
            Asset(
                id="media",
                path="a.mkv",
                duration=2,
                streams=["video", "audio"],
            )
        ],
        sequences=[Sequence(id="main", fps=24, tracks=tracks)],
    )


def test_import_json_srt_vtt_and_roundtrip(tmp_path):
    project = _media_project()
    srt = tmp_path / "lines.srt"
    srt.write_text(
        "1\n00:00:00,500 --> 00:00:01,250\nHello there\n\n"
        "2\n00:00:01,500 --> 00:00:02,000\nSecond line\n",
        encoding="utf8",
    )
    report = import_observations(project, tmp_path, srt, "media")
    assert report["provider"] == "import-srt" and report["count"] == 2
    assert len(report["operations"]) == 1
    ops = [AnalysisEdit.model_validate(op) for op in report["operations"]]
    project = apply(project, *ops)
    first, second = project.observations
    assert first.kind == "speech" and first.stream == "audio"
    assert first.start == Fraction(1, 2) and first.end == Fraction(5, 4)
    assert first.text == "Hello there" and first.provider == "import-srt"
    assert second.start == Fraction(3, 2) and second.text == "Second line"
    assert Project.model_validate_json(project.model_dump_json()) == project
    assert query_observations(project)["observations"][0]["source"]["provider"] == "import-srt"

    vtt = tmp_path / "lines.vtt"
    vtt.write_text(
        "WEBVTT\n\n00:00:00.250 --> 00:00:00.750\nSpoken cue\n", encoding="utf8"
    )
    vtt_report = import_observations(project, tmp_path, vtt, "media")
    assert vtt_report["provider"] == "import-vtt"
    project = apply(project, *[AnalysisEdit.model_validate(o) for o in vtt_report["operations"]])
    assert len([o for o in project.observations if o.provider == "import-vtt"]) == 1

    payload = [
        {
            "kind": "word",
            "start": 0.25,
            "end": 0.5,
            "text": "Hi",
            "speaker": "A",
            "confidence": 0.9,
        },
        {"kind": "beat", "start": "1.0", "confidence": 0.8},
        {"kind": "shot", "start": 0, "end": "2/3"},
    ]
    data_path = tmp_path / "bundle.json"
    data_path.write_text(json.dumps(payload), encoding="utf8")
    bundle = import_observations(
        project, tmp_path, data_path, "media", provider="transcript"
    )
    assert bundle["count"] == 3 and len(bundle["operations"]) == 2
    project = apply(project, *[AnalysisEdit.model_validate(o) for o in bundle["operations"]])
    imported = [o for o in project.observations if o.provider == "transcript"]
    kinds = [o.kind for o in imported]
    assert kinds.count("word") == 1 and kinds.count("beat") == 1 and kinds.count("shot") == 1
    word = next(o for o in imported if o.kind == "word")
    beat = next(o for o in imported if o.kind == "beat")
    shot = next(o for o in imported if o.kind == "shot")
    assert word.stream == "audio" and word.text == "Hi" and word.speaker == "A"
    assert word.start == Fraction(1, 4) and word.end == Fraction(1, 2)
    assert beat.end is None and beat.stream == "audio"
    assert shot.stream == "video" and shot.end == Fraction(2, 3)
    with pytest.raises(ValueError, match="kind"):
        bad = tmp_path / "bad.json"
        bad.write_text('[{"kind":"nope","start":0,"end":1}]', encoding="utf8")
        import_observations(project, tmp_path, bad, "media")


def test_manual_correction_survives_rerun_and_stale_fingerprint_invalidation():
    project = Project(
        assets=[
            Asset(
                id="a",
                path="a.mkv",
                duration=2,
                streams=["audio"],
                info={"fingerprint": "aaa"},
            ),
            Asset(
                id="b",
                path="b.mkv",
                duration=2,
                streams=["audio"],
                info={"fingerprint": "bbb"},
            ),
        ],
        sequences=[Sequence(id="main", fps=24)],
    )
    settings = '{"frame_ms":20}'
    original = Observation(
        id="a.vad.0000",
        kind="speech",
        asset="a",
        stream="audio",
        start="1/2",
        end=1,
        provider="vad",
        settings=settings,
        fingerprint="aaa",
        confidence=0.9,
    )
    project = apply(project, ObservationEdit(observation=original))
    corrected = original.model_copy(update={"start": Fraction(9, 20), "manual": True})
    project = apply(project, ObservationEdit(observation=corrected))
    assert project.observations[0].start == Fraction(9, 20)
    assert project.observations[0].manual is True
    rerun = apply(
        project,
        AnalysisEdit(
            asset="a",
            stream="audio",
            provider="vad",
            version="1",
            settings=settings,
            observations=(
                Observation(
                    id="a.vad.0000",
                    kind="speech",
                    asset="a",
                    stream="audio",
                    start="1/2",
                    end=1,
                    provider="vad",
                    settings=settings,
                    fingerprint="aaa",
                ),
                Observation(
                    id="a.vad.0001",
                    kind="speech",
                    asset="a",
                    stream="audio",
                    start="3/2",
                    end="7/4",
                    provider="vad",
                    settings=settings,
                    fingerprint="aaa",
                ),
            ),
            replace=True,
        ),
    )
    by_id = {o.id: o for o in rerun.observations}
    assert by_id["a.vad.0000"].start == Fraction(9, 20)
    assert by_id["a.vad.0000"].manual is True
    assert "a.vad.0001" in by_id

    # Observations on another asset remain valid when this file is replaced.
    other = Observation(
        id="b.vad.0000",
        kind="speech",
        asset="b",
        stream="audio",
        start=0,
        end="1/2",
        provider="vad",
        settings=settings,
        fingerprint="bbb",
    )
    project = apply(rerun, ObservationEdit(observation=other))
    replaced = apply(
        project,
        UpdateAsset(asset=project.asset("a").model_copy(update={
            "info": project.asset("a").info.model_copy(update={"fingerprint": "aaa-new"})
        })),
    )
    valid = query_observations(replaced)
    assert {row["asset"] for row in valid["observations"]} == {"b"}
    assert valid["stale"] == 2
    with_stale = query_observations(replaced, include_stale=True)
    assert with_stale["stale"] == 2
    assert all(row["valid"] for row in with_stale["observations"] if row["asset"] == "b")
    assert all(not row["valid"] for row in with_stale["observations"] if row["asset"] == "a")
    with pytest.raises(ValueError, match="stale"):
        locate_observation(replaced, "a.vad.0001")
    project = apply(project, ObservationEdit(observation=other, remove=True))
    assert all(o.id != "b.vad.0000" for o in project.observations)
    # A colliding generated ID never overwrites a manual correction.
    guarded = apply(
        project,
        AnalysisEdit(
            asset="a",
            stream="audio",
            provider="vad",
            version="1",
            settings='{"different":true}',
            observations=(
                Observation(
                    id="a.vad.0000",
                    kind="speech",
                    asset="a",
                    stream="audio",
                    start="1/2",
                    end=1,
                    provider="vad",
                    settings='{"different":true}',
                    fingerprint="aaa",
                ),
            ),
        ),
    )
    assert guarded.observations[0].start == Fraction(9, 20)
    assert guarded.observations[0].manual is True
    duplicate = Observation(
        id="dup",
        kind="speech",
        asset="a",
        stream="audio",
        start=0,
        end="1/2",
        provider="vad",
        settings="",
        fingerprint="aaa",
    )
    with pytest.raises(ValueError, match="Duplicate observation ID"):
        AnalysisEdit(
            asset="a",
            stream="audio",
            provider="vad",
            settings="",
            observations=(duplicate, duplicate),
        )


def test_source_events_map_through_repeated_reversed_and_rate_clips():
    project = Project(
        assets=[Asset(id="src", path="src.mkv", duration=4, streams=["video", "audio"])],
        sequences=[
            Sequence(
                id="main",
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(id="first", asset="src", span={"start": 0, "end": 24}),
                            Clip(
                                id="second",
                                asset="src",
                                span={"start": 24, "end": 48},
                                source_in=2,
                            ),
                            Clip(
                                id="back",
                                asset="src",
                                span={"start": 48, "end": 72},
                                source_in=1,
                                rate=-1,
                            ),
                        ],
                    ),
                    Track(
                        id="A1",
                        kind="audio",
                        clips=[
                            Clip(
                                id="revvoice",
                                asset="src",
                                span={"start": 0, "end": 12},
                                source_in="1/2",
                                rate=-1,
                            )
                        ],
                    ),
                ],
            )
        ],
        observations=[
            Observation(
                id="cut",
                kind="shot",
                asset="src",
                start="1/4",
                end="1/2",
                text="cut",
                fingerprint="old-or-manual",
            ),
            Observation(
                id="phrase",
                kind="speech",
                asset="src",
                start="1/4",
                end="1/2",
                text="word",
            ),
        ],
    )
    project = apply(project, ObservationEdit(observation=project.observations[0]))
    cut = next(o for o in project.observations if o.id == "cut")
    found = occurrences(project, cut)
    assert [(item["clip"], item["start"], item["end"], item["reversed"]) for item in found] == [
        ("first", 6, 12, False),
        ("back", 60, 66, True),
    ]
    with pytest.raises(ValueError, match="specify clip_id or occurrence"):
        locate_observation(project, "cut")
    assert locate_observation(project, "cut", clip_id="back")["reversed"] is True
    assert locate_observation(project, "cut", occurrence=0)["clip"] == "first"
    with pytest.raises(ValueError, match="out of range"):
        locate_observation(project, "cut", occurrence=7)
    with pytest.raises(ValueError, match="no occurrence"):
        locate_observation(project, "cut", clip_id="second")
    windowed = timeline_observations(
        project, sequence="main", window=FrameRange(start=8, end=20), kind="shot"
    )
    assert [(row["clip"], row["start"], row["end"]) for row in windowed["occurrences"]] == [
        ("first", 6, 12)
    ]
    reversed_only = timeline_observations(
        project, sequence="main", window=FrameRange(start=58, end=64), kind="shot"
    )
    assert [(row["clip"], row["start"], row["end"]) for row in reversed_only["occurrences"]] == [
        ("back", 60, 66)
    ]
    phrase = next(o for o in project.observations if o.id == "phrase")
    speech = occurrences(project, phrase, clip_id="revvoice")
    assert len(speech) == 1
    assert (speech[0]["start"], speech[0]["end"], speech[0]["reversed"]) == (0, 6, True)
    assert speech[0]["source"]["start"] == "1/4"

    # Replacing one shot removes only that occurrence; the repeated source persists.
    replaced = apply(
        project,
        Register(
            asset=Asset(
                id="other",
                path="other.mkv",
                duration=2,
                streams=["video", "audio"],
            )
        ),
        Replace(track="V1", clip_id="first", asset="other", source_in=0),
    )
    remaining = occurrences(replaced, replaced.observations[0])
    # Reconstruct cut observation without stale fingerprint; clip replacement leaves source obs.
    remaining = occurrences(
        replaced, next(o for o in replaced.observations if o.id == "cut"), allow_stale=True
    )
    assert [item["clip"] for item in remaining] == ["back"]
    assert locate_observation(
        replaced, "cut", allow_stale=True
    )["clip"] == "back"


def _wav(path: Path, samples: np.ndarray, rate: int):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        data = (np.clip(samples, -1, 1) * 32767).astype("<i2")
        handle.writeframes(data.tobytes())
    return path


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_local_analysis_detects_speech_onsets_beats_and_shots(tmp_path):
    root = tmp_path
    rate = 22050
    time = np.arange(int(rate * 3.2)) / rate
    speech = np.zeros_like(time)
    for first, last in [(0.5, 1.0), (1.8, 2.5)]:
        active = (time >= first) & (time < last)
        speech[active] = 0.5 * np.sin(2 * np.pi * 440 * time[active])
    _wav(root / "speech.wav", speech, rate)
    clicks = np.zeros_like(time)
    for index in range(6):
        start = 0.5 + 0.5 * index
        active = (time >= start) & (time < start + 0.02)
        clicks[active] = 0.8 * np.sin(2 * np.pi * 1000 * time[active]) * np.hanning(
            active.sum()
        )
    _wav(root / "beats.wav", clicks, rate)
    width, height, fps = 64, 48, 24
    frames = []
    for color in [(255, 0, 0), (0, 0, 255), (0, 255, 0)]:
        for index in range(24):
            frame = np.empty((height, width, 3), np.uint8)
            frame[:, :, 0], frame[:, :, 1], frame[:, :, 2] = color
            frame[index:index + 8, 20:28] = 255 - np.array(color, np.uint8)
            frames.append(frame.tobytes())
    shots_path = root / "shots.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-c:v",
            "ffv1",
            str(shots_path),
        ],
        input=b"".join(frames),
        check=True,
    )
    project = Project(sequences=[Sequence(id="main", fps=fps, width=width, height=height)])
    for name, path in [
        ("speech", root / "speech.wav"),
        ("beats", root / "beats.wav"),
        ("shots", shots_path),
    ]:
        project = apply(project, Register(asset=probe(name, path)))

    vad = analyze_asset(project, root, "speech", "speech")
    assert vad["count"] == 2 and vad["cached"] is False
    for row, (first, last) in zip(
        vad["observations"], [(0.5, 1.0), (1.8, 2.5)], strict=False
    ):
        assert abs(float(Fraction(row["start"])) - first) <= 0.04
        assert abs(float(Fraction(row["end"])) - last) <= 0.04
        assert row["kind"] == "speech" and row["provider"] == "vad"
        assert row["fingerprint"] == project.asset("speech").info.fingerprint
    repeated = analyze_asset(project, root, "speech", "speech")
    assert repeated["cached"] is True
    assert repeated["observations"] == vad["observations"]
    tuned = analyze_asset(project, root, "speech", "speech", cache=False, min_gap_ms=200)
    assert tuned["cached"] is False and tuned["settings"] != vad["settings"]
    with pytest.raises(ValueError, match="Unknown analysis option"):
        analyze_asset(project, root, "speech", "speech", nonsense=True)

    onsets = analyze_asset(project, root, "beats", "onsets")
    assert onsets["count"] == 6
    for row, index in zip(onsets["observations"], range(6), strict=False):
        assert abs(float(Fraction(row["start"])) - (0.5 + 0.5 * index)) <= 0.03
        assert row["kind"] == "beat" and row["end"] is None
    beats = analyze_asset(project, root, "beats", "beats")
    assert beats["count"] == 6
    assert beats["details"]["bpm"] == pytest.approx(120, abs=0.5)
    for row, index in zip(beats["observations"], range(6), strict=False):
        assert abs(float(Fraction(row["start"])) - (0.5 + 0.5 * index)) <= 0.03
        assert row["provider"] == "beat-grid"

    shots = analyze_asset(project, root, "shots", "shots")
    assert shots["details"] == {"cuts": 2, "shots": 3}
    starts = [float(Fraction(o["start"])) for o in shots["observations"]]
    ends = [float(Fraction(o["end"])) for o in shots["observations"]]
    assert starts == pytest.approx([0.0, 1.0, 2.0], abs=1e-6)
    assert ends == pytest.approx([1.0, 2.0, 3.0], abs=1e-6)
    assert shots["observations"][0]["stream"] == "video"
    assert len(list((root / ".osc" / "analysis").glob("*.json"))) >= 4
    with pytest.raises(ValueError, match="Unknown asset"):
        analyze_asset(project, root, "missing", "shots")


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_cli_observe_analyze_and_timeline_query(tmp_path, capsys, monkeypatch):
    from openscissors.cli import main

    root = tmp_path
    rate = 22050
    time = np.arange(int(rate * 2.2)) / rate
    clicks = np.zeros_like(time)
    for index in range(4):
        start = 0.25 + 0.5 * index
        active = (time >= start) & (time < start + 0.02)
        clicks[active] = 0.8 * np.sin(2 * np.pi * 1000 * time[active])
    _wav(root / "beats.wav", clicks, rate)
    store = Store(root / "project.osc.json")
    store.create(
        Project(
            sequences=[
                Sequence(
                    id="main",
                    fps=24,
                    tracks=[Track(id="A", kind="audio")],
                )
            ]
        )
    )
    monkeypatch.chdir(root)

    def call(*args):
        assert main(["-p", str(store.path), *args]) == 0
        return json.loads(capsys.readouterr().out)

    imported = call("import", "beats", "beats.wav")
    assert imported["asset"]["streams"] == ["audio"]
    batch = [
        {
            "op": "place",
            "track": "A",
            "clip": {
                "id": "voice",
                "asset": "beats",
                "span": {"start": 0, "end": 24},
            },
        }
    ]
    batch_path = root / "batch.json"
    batch_path.write_text(json.dumps(batch), encoding="utf8")
    call("apply", str(batch_path))
    analyzed = call("analyze", "beats", "--kind", "beats")
    assert analyzed["count"] == 4 and analyzed["cached"] is False
    assert store.load().revision == analyzed["revision"]
    again = call("analyze", "beats", "--kind", "beats")
    assert again["cached"] is True and again["revision"] == analyzed["revision"]
    listed = call("observe", "query")
    assert len(listed["observations"]) == 4
    mapped = call(
        "observe", "query", "--timeline", "--sequence", "main", "--range", "0", "12"
    )
    assert mapped["occurrences"]
    assert all(row["clip"] == "voice" for row in mapped["occurrences"])

    srt = root / "lines.srt"
    srt.write_text(
        "1\n00:00:00,250 --> 00:00:00,750\nClip one\n", encoding="utf8"
    )
    imported_obs = call("observe", "import", str(srt), "--asset", "beats")
    assert imported_obs["count"] == 1
    assert call("observe", "query", "--kind", "speech")["observations"][0]["text"] == "Clip one"


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg tools required")
def test_mcp_query_analysis_and_observations_apply(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    root = tmp_path
    rate = 22050
    time = np.arange(int(rate * 2.2)) / rate
    clicks = np.zeros_like(time)
    for index in range(4):
        start = 0.25 + 0.5 * index
        active = (time >= start) & (time < start + 0.02)
        clicks[active] = 0.8 * np.sin(2 * np.pi * 1000 * time[active])
    path = _wav(root / "beats.wav", clicks, rate)
    store = Store(root / "studio.json")
    store.create(
        Project(
            assets=[probe("beats", path)],
            sequences=[Sequence(id="main", fps=24, width=64, height=48)],
        )
    )

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "openscissors", "-p", str(store.path), "mcp"],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            discovery = await call("discover")
            assert "observation" in discovery["operations"]
            assert "analysis" in discovery["operations"]
            proposed = await call(
                "query",
                kind="analysis",
                options={"asset": "beats", "kind": "beats"},
            )
            assert proposed["count"] == 4 and proposed["operations"]
            applied = await call(
                "edit",
                operations=proposed["operations"],
                expected_revision=0,
            )
            assert applied["revision"] == 1
            observed = await call("query", kind="observations")
            assert len(observed["observations"]) == 4
            assert observed["observations"][0]["confidence"] is not None

    asyncio.run(exercise())
