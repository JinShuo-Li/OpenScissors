import json
import wave

import numpy as np
import pytest

from openscissors.scoring.audio_io import write_audio_file
from openscissors.scoring.dubbing import assemble_dub


def line(**kwargs):
    return {
        "file": "voice.wav",
        "text": "你好",
        "speaker": "A",
        "start": 0.95,
        "end": 1,
        **kwargs,
    }


def sheet(tmp_path, *rows):
    path = tmp_path / "lines.json"
    path.write_text(json.dumps({"lines": rows}), encoding="utf8")
    return path


def read(path):
    with wave.open(str(path)) as f:
        assert (f.getframerate(), f.getnchannels(), f.getsampwidth()) == (48000, 2, 2)
        return np.frombuffer(f.readframes(f.getnframes()), "<i2").reshape(-1, 2).astype(int)


def test_dub_stems_pauses_overrun_and_subtitles(tmp_path):
    write_audio_file(tmp_path / "voice.wav", np.full(2400, 0.9), sample_rate=24000)
    with wave.open(str(tmp_path / "b.wav"), "wb") as f:
        f.setparams((1, 2, 48000, 4800, "NONE", ""))
        f.writeframes(np.full(4800, 25000, "<i2").tobytes())
    src = sheet(
        tmp_path, line(file="b.wav", start=1, end=1.2, speaker="../B", text="Again"), line()
    )
    dest = tmp_path / "dub"
    report = assemble_dub(src, dest)
    assert report == json.loads((dest / "report.json").read_text())
    assert report["rerecord_lines"] == [2]
    assert report["lines"][1]["overrun"] == 0.05
    assert report["gain"] < 1
    mix = read(dest / "dub.wav")
    assert len(mix) == 57600
    assert not mix[:45600].any() and not mix[52800:].any()
    assert mix[48000, 0] == 32767 and mix[47999, 1] > 0
    stems = sum(read(dest / p) for p in report["stems"].values())
    np.testing.assert_allclose(stems, mix, atol=1)
    assert (
        (dest / "captions.srt")
        .read_text(encoding="utf8")
        .startswith("1\n00:00:00,950 --> 00:00:01,050\n你好\n\n2\n00:00:01,000")
    )
    with pytest.raises(FileExistsError):
        assemble_dub(src, dest)


@pytest.mark.parametrize(
    "change",
    [
        dict(start=True),
        dict(start=1),
        dict(end=float("inf")),
        dict(start=-0.01),
        dict(text=""),
        dict(file="../voice.wav"),
        dict(file="missing.wav"),
    ],
)
def test_invalid_lines_leave_no_partial_mix(tmp_path, change):
    with pytest.raises(ValueError):
        assemble_dub(sheet(tmp_path, line(**change)), tmp_path / "mix")
    assert not (tmp_path / "mix").exists()


def test_truncated_take(tmp_path):
    path = tmp_path / "voice.wav"
    write_audio_file(path, np.ones(1024) * 0.2)
    path.write_bytes(path.read_bytes()[:-64])
    with pytest.raises(ValueError, match="Truncated"):
        assemble_dub(sheet(tmp_path, line()), tmp_path / "mix")
