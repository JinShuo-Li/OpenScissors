"""Exercise the real loudness filters with synthetic takes, including interior pauses."""

import json
import shutil
import wave

import av
import numpy as np
import pytest

from openscissors.scoring.voiceover import PROFILES, process_voice

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires FFmpeg")


def recording(path, samples):
    with wave.open(str(path), "wb") as writer:
        writer.setparams((1, 2, 44100, 0, "NONE", "NONE"))
        writer.writeframes(samples.astype("<i2").tobytes())


def decode_stem(path):
    # Python 3.11 wave cannot read the extensible headers FFmpeg writes for PCM24.
    with av.open(str(path)) as reader:
        stream = reader.streams.audio[0]
        assert stream.codec_context.name == "pcm_s24le"
        assert stream.codec_context.sample_rate == 48000
        assert stream.codec_context.channels == 2
        return np.concatenate([f.to_ndarray().reshape(-1, 2) for f in reader.decode(stream)])


@needs_ffmpeg
@pytest.mark.parametrize("profile", list(PROFILES))
def test_prepare_take_preserves_pause_and_targets_loudness(tmp_path, profile):
    take = tmp_path / "take 01.wav"
    output = tmp_path / "master" / "voice.wav"
    tone = 4500 * np.sin(np.arange(88200) * 2 * np.pi * 220 / 44100)
    recording(take, np.concatenate([tone, np.zeros(22050), tone]))
    report = process_voice(take, output, profile)
    json.dumps(report, allow_nan=False)
    assert report["normalization"] in {"linear", "dynamic"}
    assert abs(report["output_lufs"] - PROFILES[profile]["target_lufs"]) < 0.5
    assert report["true_peak_dbtp"] <= -1.9
    assert report["samples"] == 216000
    assert np.allclose(report["speech_seconds"], [[0, 2], [2.5, 4.5]], atol=0.025)
    samples = decode_stem(output)
    assert samples.shape == (216000, 2)
    assert not samples[105600:110400].any()


@needs_ffmpeg
def test_silent_take_is_not_amplified(tmp_path):
    take = tmp_path / "take.wav"
    output = tmp_path / "out.wav"
    recording(take, np.zeros(44100))
    output.write_bytes(b"prior")
    report = process_voice(take, output, overwrite=True)
    json.dumps(report, allow_nan=False)
    assert report["speech_seconds"] == []
    assert report["normalization"] == "bypassed"
    assert report["warnings"]
    assert not decode_stem(output).any()


def test_invalid_requests_and_failure_do_not_destroy_audio(tmp_path):
    take = tmp_path / "invalid.wav"
    output = tmp_path / "out.wav"
    take.write_bytes(b"invalid")
    output.write_bytes(b"prior")
    with pytest.raises(ValueError, match="distinct"):
        process_voice(take, take, overwrite=True)
    with pytest.raises(ValueError, match="extension"):
        process_voice(take, take.with_suffix(".flac"))
    with pytest.raises(ValueError, match="profile"):
        process_voice(take, output, "unknown")
    with pytest.raises(FileExistsError):
        process_voice(take, output)
    with pytest.raises(ValueError):
        process_voice(take, output, overwrite=True)
    assert output.read_bytes() == b"prior"
