"""Rendering contracts and acoustic landmarks for the built-in effects."""

import json
import wave

import numpy as np
import pytest

from openscissors.scoring.audio_io import write_audio_file
from openscissors.scoring.foley import EFFECTS, synth_effect


def rms(x):
    return float(np.sqrt(np.mean(x**2)))


@pytest.mark.parametrize("name", EFFECTS)
def test_effect_defaults_and_seed(name):
    preset = json.loads(json.dumps(EFFECTS[name]))
    audio = synth_effect(name)
    assert audio.shape == (round(preset["seconds"] * 48000), 2)
    assert np.isfinite(audio).all()
    assert np.all(audio[[0, -1]] == 0)
    assert np.max(np.abs(audio)) == pytest.approx(10 ** (preset["peak_dbfs"] / 20))
    assert rms(audio.mean(axis=1)) > 0.45 * rms(audio) > 0
    assert not np.array_equal(audio[:, 0], audio[:, 1])
    short = synth_effect(name, 0.02, seed=0)
    assert short.shape == (960, 2) and np.isfinite(short).all()
    assert np.array_equal(short, synth_effect(name, 0.02, seed=0))
    assert not np.array_equal(short, synth_effect(name, 0.02, seed=1))


def test_effect_wav_and_dynamics(tmp_path):
    path = tmp_path / "pass.wav"
    sweep = synth_effect("whoosh", 0.40001, seed=19)
    write_audio_file(path, sweep)
    with wave.open(str(path)) as wav:
        assert (wav.getnframes(), wav.getnchannels(), wav.getframerate()) == (19200, 2, 48000)
    assert rms(sweep[:9600, 0]) > rms(sweep[:9600, 1])
    assert rms(sweep[9600:, 1]) > rms(sweep[9600:, 0])
    rise = synth_effect("riser", 1)
    assert rms(rise[-12000:]) > 3 * rms(rise[:12000])
    hit = synth_effect("impact", 1)
    assert rms(hit[:12000]) > 6 * rms(hit[-12000:])
    bell = synth_effect("chime", 1).mean(axis=1)
    assert abs(np.argmax(abs(np.fft.rfft(bell))) - 880) <= 1


@pytest.mark.parametrize("seconds", [True, 0, -1, 0.019, 30.01, "3", np.inf, np.nan])
def test_reject_invalid_duration(seconds):
    with pytest.raises(ValueError, match="seconds"):
        synth_effect("wind", seconds)


def test_reject_unknown_and_invalid_seed():
    with pytest.raises(ValueError, match="Unknown"):
        synth_effect("unknown")
    for seed in (-1, 8.5, True, "seed"):
        with pytest.raises(ValueError, match="seed"):
            synth_effect("click", seed=seed)
