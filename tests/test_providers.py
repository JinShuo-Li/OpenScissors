import shutil
import sys
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from openscissors import Asset, Observation, Project, Sequence
from openscissors.analysis import analyze_asset
from openscissors.providers import (
    _available_asr,
    available_providers,
    diarize_analysis,
    transcribe_analysis,
)
from openscissors.search import build_index, query_search

HAS_FFMPEG = all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe"))


def _write_wav(path: Path, segments, rate: int = 16000):
    samples = []
    for duration, frequency in segments:
        count = int(round(duration * rate))
        times = np.arange(count) / rate
        samples.append(0.25 * np.sin(2 * np.pi * frequency * times))
    joined = np.concatenate(samples) if samples else np.zeros(0)
    pcm = (np.clip(joined, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.tobytes())
    return Fraction(len(pcm), rate)


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf8")
    path.chmod(0o755)
    return path


def _audio_project(tmp_path):
    duration = _write_wav(tmp_path / "audio.wav", [(2.0, 440)])
    project = Project(
        assets=[
            Asset(
                id="audio",
                path="audio.wav",
                duration=duration,
                streams=("audio",),
            )
        ],
        sequences=[Sequence(id="main")],
    )
    return project, duration


def test_provider_discovery_is_declarative(monkeypatch, tmp_path):
    marker = tmp_path / "executed"
    monkeypatch.setenv("OPENSCISSORS_WHISPER_CLI", str(marker))
    monkeypatch.setenv("OPENSCISSORS_WHISPER", str(marker))
    report = available_providers()
    assert set(report) == {"asr", "speakers", "visual_search"}
    assert set(report["asr"]) == {"whisper-cli", "whisper"}
    assert report["asr"]["whisper-cli"]["available"] is False
    assert not marker.exists()
    assert _available_asr()["speakers"]["provider"] == "speaker-cluster"


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_whisper_cli_adapter_runs_locally_parses_words_and_caches(tmp_path):
    project, _ = _audio_project(tmp_path)
    model = tmp_path / "ggml-base.bin"
    model.write_bytes(b"model")
    script = _script(
        tmp_path / "fake-whisper.cpp.py",
        """
import json, pathlib, sys
args = sys.argv[1:]
prefix = args[args.index('-of') + 1]
wav = pathlib.Path(args[args.index('-f') + 1])
model = pathlib.Path(args[args.index('-m') + 1])
assert wav.is_file() and model.is_file()
payload = {
    "transcription": [
        {
            "offsets": {"from": 0, "to": 1200},
            "text": " Hello world ",
            "tokens": [
                {"text": " Hello", "offsets": {"from": 0, "to": 500}, "p": 0.9},
                {"text": " world", "offsets": {"from": 500, "to": 1100}, "p": 0.8},
            ],
        }
    ]
}
pathlib.Path(prefix + ".json").write_text(json.dumps(payload), encoding="utf8")
""",
    )
    report = transcribe_analysis(
        project,
        tmp_path,
        "audio",
        provider="whisper-cli",
        model=str(model),
        executable=str(script),
        word_timestamps=True,
        language="en",
    )
    assert report["kind"] == "words"
    assert report["cached"] is False
    assert report["details"]["granularity"] == "words"
    assert [item["text"] for item in report["observations"]] == ["Hello", "world"]
    assert report["observations"][0]["start"] == "0"
    assert report["observations"][1]["end"] == "11/10"
    assert report["observations"][0]["provider"] == "whisper-cli"
    assert report["observations"][0]["confidence"] == 0.9
    second = transcribe_analysis(
        project,
        tmp_path,
        "audio",
        provider="whisper-cli",
        model=str(model),
        executable=str(script),
        word_timestamps=True,
        language="en",
    )
    assert second["cached"] is True
    segment = analyze_asset(
        project,
        tmp_path,
        "audio",
        "words",
        provider="whisper-cli",
        model=str(model),
        executable=str(script),
        word_timestamps=False,
    )
    assert segment["details"]["granularity"] == "segments"
    assert [item["text"] for item in segment["observations"]] == ["Hello world"]
    assert segment["cached"] is False


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_openai_whisper_adapter_parses_segments_and_rejects_invalid_options(tmp_path):
    project, _ = _audio_project(tmp_path)
    script = _script(
        tmp_path / "fake-whisper.py",
        """
import json, pathlib, sys
args = sys.argv[1:]
source = pathlib.Path(args[0])
out = pathlib.Path(args[args.index('--output_dir') + 1])
assert source.is_file() and out.is_dir()
payload = {
    "segments": [
        {
            "start": 0.0,
            "end": 1.5,
            "text": "Hello there",
            "words": [
                {"start": 0.0, "end": 0.7, "word": "Hello", "probability": 0.95},
                {"start": 0.7, "end": 1.4, "word": "there", "probability": 0.85},
            ],
        }
    ]
}
(out / (source.stem + ".json")).write_text(json.dumps(payload), encoding="utf8")
""",
    )
    report = transcribe_analysis(
        project,
        tmp_path,
        "audio",
        provider="whisper",
        model="tiny",
        executable=str(script),
        word_timestamps=True,
    )
    assert report["details"]["granularity"] == "words"
    assert [item["text"] for item in report["observations"]] == ["Hello", "there"]
    assert report["observations"][1]["start"] == "7/10"
    assert report["observations"][1]["confidence"] == 0.85
    with pytest.raises(ValueError, match="Choose ASR provider"):
        transcribe_analysis(project, tmp_path, "audio", provider="other")
    with pytest.raises(ValueError, match="model file does not exist"):
        transcribe_analysis(
            project,
            tmp_path,
            "audio",
            provider="whisper-cli",
            executable=str(script),
            model=str(tmp_path / "missing.bin"),
        )
    with pytest.raises(ValueError, match="threads must be at least 1"):
        transcribe_analysis(
            project,
            tmp_path,
            "audio",
            provider="whisper",
            executable=str(script),
            model="tiny",
            threads=0,
        )
    with pytest.raises(ValueError, match="Unknown analysis option"):
        analyze_asset(project, tmp_path, "audio", "words", surprise=True)


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_speaker_clustering_assigns_turns_from_local_audio(tmp_path):
    duration = _write_wav(
        tmp_path / "talk.wav",
        [(0.5, 440), (0.5, 880), (0.5, 440), (0.5, 880), (0.5, 440), (0.5, 880)],
    )
    observations = []
    words = ["one", "two", "three", "four", "five", "six"]
    for index, word in enumerate(words):
        observations.append(
            Observation(
                id=f"w{index}",
                kind="word",
                asset="talk",
                start=Fraction(index, 2),
                end=Fraction(index, 2) + Fraction(2, 5),
                text=word,
                provider="manual",
            )
        )
    project = Project(
        assets=[
            Asset(
                id="talk",
                path="talk.wav",
                duration=duration,
                streams=("audio",),
            )
        ],
        observations=tuple(observations),
        sequences=[Sequence(id="main")],
    )
    report = diarize_analysis(project, tmp_path, "talk", max_speakers=2)
    assert report["kind"] == "speakers"
    assert report["details"]["source"] == "words"
    assert report["details"]["speakers"] == 2
    assert report["details"]["labels"] == ["speaker-1", "speaker-2"]
    turns = report["observations"]
    assert {turn["speaker"] for turn in turns} == {"speaker-1", "speaker-2"}
    assert turns[0]["start"] == "0"
    assert turns[-1]["end"] == "29/10"
    assigned = [turn["speaker"] for turn in turns]
    assert assigned[0] == assigned[2] == assigned[4]
    assert assigned[1] == assigned[3] == assigned[5]
    assert all(0 <= turn["confidence"] <= 1 for turn in turns)
    assert report["observations"][0]["provider"] == "speaker-cluster"
    again = diarize_analysis(project, tmp_path, "talk", max_speakers=2)
    assert again["cached"] is True
    fixed = diarize_analysis(project, tmp_path, "talk", speakers=2)
    assert fixed["details"]["speakers"] == 2
    with pytest.raises(ValueError, match="exceed max_speakers"):
        diarize_analysis(project, tmp_path, "talk", speakers=3, max_speakers=2)
    with pytest.raises(ValueError, match="Cannot form 9 speakers"):
        diarize_analysis(project, tmp_path, "talk", speakers=9, max_speakers=9)
    with pytest.raises(ValueError, match="Unknown analysis option"):
        analyze_asset(project, tmp_path, "talk", "speakers", chunk_ms=100, nope=1)


def test_visual_search_indexes_query_image_returns_spans_and_handles(tmp_path):
    from openscissors.edit import AddTrack, ObservationEdit, Place, Register, apply
    from openscissors.media import probe

    if not HAS_FFMPEG:
        pytest.skip("FFmpeg tools required")
    import subprocess

    def ffmpeg(*args):
        return subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)]
        )

    project = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, color in [("red", "red"), ("blue", "blue")]:
        path = tmp_path / f"{name}.mkv"
        ffmpeg(
            "-f", "lavfi", "-i", f"color={color}:s=64x48:r=24:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v", "ffv1", "-c:a", "pcm_s16le", path,
        )
        project = apply(project, Register(asset=probe(name, path)))
    project = apply(
        project,
        AddTrack(track="V1", kind="video"),
        Place(
            track="V1",
            clip={"id": "shot", "asset": "red", "span": {"start": 6, "end": 42}},
        ),
        ObservationEdit(
            observation=Observation(
                id="word-1",
                kind="word",
                asset="red",
                start=Fraction(1, 2),
                end=Fraction(1),
                text="camera dolly shot",
                provider="manual",
            )
        ),
    )
    Image.new("RGB", (16, 12), (255, 0, 0)).save(tmp_path / "query.png")
    index = build_index(project, tmp_path, "red", interval="1/2")
    assert index["frames"] >= 2
    assert index["cached"] is False
    reused = build_index(project, tmp_path, "red", interval="1/2")
    assert reused["cached"] is True
    visual = query_search(
        project,
        tmp_path,
        image="query.png",
        interval="1/2",
        threshold=0.75,
        context="1",
    )
    assert visual["mode"] == "image"
    assert visual["query"] == "query.png"
    assert len(visual["matches"]) == 1
    top = visual["matches"][0]
    assert top["asset"] == "red"
    assert top["confidence"] >= 0.95
    assert len(top["occurrences"]) == 1
    occurrence = top["occurrences"][0]
    assert occurrence["track"] == "V1"
    assert occurrence["clip"] == "shot"
    assert occurrence["timeline"]["start"] >= 6
    assert occurrence["timeline"]["end"] <= 42
    assert occurrence["handles"]["before"] >= 0
    assert occurrence["handles"]["after"] >= 0
    assert top["handles"]["source_before"] == "0"
    words = query_search(
        project,
        tmp_path,
        text="dolly",
        threshold=0.5,
        context="1/2",
    )
    assert words["mode"] == "text"
    assert words["matches"][0]["observation"] == "word-1"
    assert words["matches"][0]["confidence"] == 1.0
    assert words["matches"][0]["occurrences"][0]["timeline"]["start"] >= 6
    partial = query_search(project, tmp_path, text="camera missing", threshold=0.4)
    assert partial["matches"][0]["confidence"] == 0.5
    with pytest.raises(ValueError, match="exactly one"):
        query_search(project, tmp_path)
    with pytest.raises(ValueError, match="exactly one"):
        query_search(project, tmp_path, image="query.png", text="dolly")
    with pytest.raises(ValueError, match="inside the project directory"):
        outside = tmp_path.parent / "outside.png"
        Image.new("RGB", (8, 8), (255, 0, 0)).save(outside)
        try:
            query_search(project, tmp_path, image=str(outside))
        finally:
            outside.unlink(missing_ok=True)
    with pytest.raises(ValueError, match="does not exist"):
        query_search(project, tmp_path, image="missing.png")
    with pytest.raises(ValueError, match="limit must be"):
        query_search(project, tmp_path, text="dolly", limit=0)
    with pytest.raises(ValueError, match="No media video asset"):
        query_search(project, tmp_path, image="query.png", asset_id="nope")
