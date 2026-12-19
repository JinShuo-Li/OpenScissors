import subprocess
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from openscissors import Clip, Sequence, Track
from openscissors.sound import (
    GainKey,
    Mix,
    duck_envelope,
    gain_db_at,
    graph,
)
from openscissors.timing import FrameRange


def _dc_wav(path: Path, seconds: int = 5, rate: int = 48000) -> Path:
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(np.full(seconds * rate, 16384, dtype="<i2").tobytes())
    return path


def _render(seq: Sequence, source: Path, tmp_path: Path) -> np.ndarray:
    filters = graph(seq, {"tone": 0}, 0, seq.duration_frames)
    out = tmp_path / "mix.f32"
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-i",
            str(source),
            "-filter_complex",
            filters,
            "-map",
            "[a]",
            "-f",
            "f32le",
            "-ar",
            str(seq.sample_rate),
            "-ac",
            "2",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return np.fromfile(out, dtype="<f4").reshape(-1, 2)[:, 0]


def _sequence(
    clip_mix: Mix | None = None,
    track_mix: Mix | None = None,
    master: Mix | None = None,
    *,
    start: int = 0,
    end: int = 50,
) -> Sequence:
    clip = Clip(
        id="c",
        asset="tone",
        span=FrameRange(start=start, end=end),
        mix=clip_mix or Mix(),
    )
    return Sequence(
        id="main",
        width=64,
        height=48,
        fps=10,
        sample_rate=48000,
        master=master or Mix(),
        tracks=[Track(id="A", kind="audio", mix=track_mix or Mix(), clips=[clip])],
    )


def test_duck_envelope_worked_example_samples_and_ramps():
    envelope = duck_envelope([[1.0, 2.2], [2.35, 3.5]])
    assert [key.at for key in envelope.keys] == [
        Fraction(9, 10),
        Fraction(49, 50),
        Fraction(15, 4),
        Fraction(87, 20),
    ]
    assert [key.gain_db for key in envelope.keys] == [0.0, -8.0, -8.0, 0.0]
    assert envelope.boundaries == (43200, 47040, 180000, 208800)
    assert not envelope.missing_lead_in
    assert not envelope.start_clamped
    assert not envelope.end_clamped
    assert gain_db_at(envelope.keys, 0, 48000) == 0.0
    assert gain_db_at(envelope.keys, 43200, 48000) == pytest.approx(0.0)
    assert gain_db_at(envelope.keys, 45120, 48000) == pytest.approx(-4.0)
    assert gain_db_at(envelope.keys, 47040, 48000) == pytest.approx(-8.0)
    assert gain_db_at(envelope.keys, 100000, 48000) == pytest.approx(-8.0)
    assert gain_db_at(envelope.keys, 180000, 48000) == pytest.approx(-8.0)
    assert gain_db_at(envelope.keys, 194400, 48000) == pytest.approx(-4.0)
    assert gain_db_at(envelope.keys, 208800, 48000) == pytest.approx(0.0)
    assert gain_db_at(envelope.keys, 300000, 48000) == pytest.approx(0.0)


def test_duck_envelope_merges_overlapping_ducks():
    envelope = duck_envelope([[1.0, 1.2], [1.35, 1.6]])
    assert [key.at for key in envelope.keys] == [
        Fraction(9, 10),
        Fraction(49, 50),
        Fraction(37, 20),
        Fraction(49, 20),
    ]
    assert [key.gain_db for key in envelope.keys] == [0.0, -8.0, -8.0, 0.0]
    for moment in (1.3, 1.4, 1.5, 1.8):
        assert gain_db_at(envelope.keys, round(moment * 48000), 48000) == pytest.approx(-8.0)


def test_duck_envelope_clamps_media_edges_and_reports_missing_lead_in():
    envelope = duck_envelope(
        [[0.05, 0.3]],
        lead_ms=100,
        attack_ms=80,
        hold_ms=250,
        release_ms=600,
        duration=0.5,
    )
    assert envelope.missing_lead_in
    assert envelope.start_clamped
    assert envelope.end_clamped
    assert envelope.keys[0].at == 0
    assert envelope.keys[0].gain_db == pytest.approx(-5.0)
    assert envelope.keys[-1].at == Fraction(1, 2)
    assert envelope.keys[-1].gain_db == pytest.approx(-8.0)
    assert envelope.boundaries == (0, 1440, 24000)
    assert all(0 <= key.at <= Fraction(1, 2) for key in envelope.keys)
    # Before the input speech there is a partial duck at timeline zero, not silence.
    assert gain_db_at(envelope.keys, 0, 48000) == pytest.approx(-5.0)
    assert gain_db_at(envelope.keys, 1440, 48000) == pytest.approx(-8.0)

    empty = duck_envelope([], duration=0.5)
    assert empty.keys == ()
    assert empty.boundaries == ()
    with pytest.raises(ValueError, match="end after start"):
        duck_envelope([[1.0, 1.0]])
    with pytest.raises(ValueError, match="positive"):
        duck_envelope([[1.0, 2.0]], attack_ms=0)
    with pytest.raises(ValueError, match="between 0 and 100"):
        duck_envelope([[1.0, 2.0]], reduction_db=200)


def test_gain_keys_validate_order_and_roundtrip():
    with pytest.raises(ValueError, match="strictly increasing"):
        Mix(gain_keys=(GainKey(at=1, gain_db=-3), GainKey(at=1, gain_db=-6)))
    with pytest.raises(ValueError, match="strictly increasing"):
        Mix(gain_keys=(GainKey(at=2, gain_db=0), GainKey(at=1, gain_db=-6)))
    with pytest.raises(ValueError):
        GainKey(at=-1, gain_db=0)
    with pytest.raises(ValueError):
        GainKey(at=1, gain_db=100)
    mix = Mix(
        gain_db=-3,
        gain_keys=(GainKey(at=Fraction(1, 2), gain_db=-8), GainKey(at=2, gain_db=0)),
    )
    assert Mix.model_validate_json(mix.model_dump_json()) == mix


def test_track_envelope_renders_on_absolute_samples_and_keeps_manual_gain(tmp_path):
    source = _dc_wav(tmp_path / "dc.wav")
    base = _render(_sequence(), source, tmp_path)
    envelope = duck_envelope([[1.0, 2.2], [2.35, 3.5]])
    mix = Mix(gain_db=-3, gain_keys=envelope.keys)
    seq = _sequence(track_mix=mix)
    filters = graph(seq, {"tone": 0}, 0, seq.duration_frames)
    assert "volume=-3.0dB" in filters
    assert filters.count("aevalsrc=") == 1
    assert "amultiply" in filters
    sample = _render(seq, source, tmp_path)
    assert len(sample) == len(base) == 240000
    assert abs(base[1000]) > 0.2
    checks = {
        1000: 10 ** (-3 / 20),
        43200: 10 ** (-3 / 20),
        45120: 10 ** ((-3 - 4) / 20),
        47040: 10 ** ((-3 - 8) / 20),
        100000: 10 ** ((-3 - 8) / 20),
        180000: 10 ** ((-3 - 8) / 20),
        194400: 10 ** ((-3 - 4) / 20),
        208800: 10 ** (-3 / 20),
        230000: 10 ** (-3 / 20),
    }
    for index, ratio in checks.items():
        assert sample[index] == pytest.approx(base[index] * ratio, rel=2e-3), index
    # Samples on either side of the exact plateau boundary are ordered correctly.
    assert sample[47039] > sample[47040]
    assert sample[208799] < sample[208800]


def test_clip_envelope_uses_timeline_sample_clock_after_delay(tmp_path):
    source = _dc_wav(tmp_path / "dc.wav")
    keys = (
        GainKey(at=0, gain_db=0),
        GainKey(at=Fraction(6, 5), gain_db=0),
        GainKey(at=Fraction(3, 2), gain_db=-12),
    )
    base = _render(_sequence(start=12), source, tmp_path)
    seq = _sequence(clip_mix=Mix(gain_keys=keys), start=12)
    sample = _render(seq, source, tmp_path)
    assert abs(sample[1000]) < 1e-6
    start = 57600
    end = 72000
    for index in (57800, 65000):
        expected = 10 ** (-12 * (index - start) / (end - start) / 20)
        assert sample[index] == pytest.approx(base[index] * expected, rel=2e-3), index
    assert sample[100000] == pytest.approx(base[100000] * 10 ** (-12 / 20), rel=2e-3)


def test_master_envelope_applies_outside_solo(tmp_path):
    source = _dc_wav(tmp_path / "dc.wav")
    envelope = duck_envelope([[1.0, 2.4]])
    base = _render(_sequence(), source, tmp_path)
    seq = _sequence(master=Mix(gain_keys=envelope.keys))
    filters = graph(seq, {"tone": 0}, 0, seq.duration_frames)
    assert filters.count("aevalsrc=") == 1
    sample = _render(seq, source, tmp_path)
    assert sample[100000] == pytest.approx(base[100000] * 10 ** (-8 / 20), rel=2e-3)
    assert sample[2000] == pytest.approx(base[2000], rel=2e-3)
