"""Local, reproducible stereo spot effects and ambience for the timeline."""

from __future__ import annotations

import math

import numpy as np

_RATE = 48_000
EFFECTS = {
    "whoosh": {
        "seconds": 0.65,
        "description": "Left-to-right air pass with a central accent",
        "peak_dbfs": -8,
    },
    "impact": {
        "seconds": 1.2,
        "description": "Falling bass strike with a short brittle attack",
        "peak_dbfs": -6,
    },
    "riser": {
        "seconds": 3.0,
        "description": "Ascending tonal swell into a cut",
        "peak_dbfs": -10,
    },
    "click": {
        "seconds": 0.08,
        "description": "Dry mechanical tap with a return tick",
        "peak_dbfs": -12,
    },
    "chime": {
        "seconds": 2.4,
        "description": "A5 struck glass with decaying partials",
        "peak_dbfs": -12,
    },
    "room": {
        "seconds": 8.0,
        "description": "Low ventilation with diffuse room air",
        "peak_dbfs": -27,
    },
    "rain": {
        "seconds": 8.0,
        "description": "Steady rainfall and nearby scattered drops",
        "peak_dbfs": -18,
    },
    "wind": {
        "seconds": 8.0,
        "description": "Low gusts through rustling foliage",
        "peak_dbfs": -18,
    },
}


def _band(rng, size, low, high):
    """Shape noise with soft fourth-order skirts. Pad to avoid slow prime FFTs."""
    length = math.ceil(size / 4096) * 4096
    hz = np.fft.rfftfreq(length, 1 / _RATE)
    spectrum = np.fft.rfft(rng.standard_normal(length))
    spectrum *= (hz**4 / (hz**4 + low**4)) / (1 + (hz / high) ** 4)
    noise = np.fft.irfft(spectrum)[:size].copy()
    return noise / noise.std()


def _rain(rng, size):
    """Short resonances at irregular times, distinct for each side channel."""
    drops = np.zeros(size)
    t = np.arange(1440) / _RATE
    for pos in rng.integers(0, size, size=rng.poisson(size / _RATE * 55)):
        hz = rng.uniform(600, 3400)
        pulse = np.sin(math.tau * hz * t * (1 + 8 * t)) * np.exp(-t * rng.uniform(180, 460))
        tail = drops[pos : pos + len(t)]
        tail += rng.uniform(0.4, 3.8) * pulse[: len(tail)]
    return drops


def _layers(effect, rng, t, u):
    """Return common and differential channels to preserve the center in mono."""

    def noise(low, high):
        return _band(rng, len(t), low, high)

    def sine(cycles):
        return np.sin(math.tau * cycles)

    if effect == "whoosh":
        body = np.exp(-35 * (u - 0.48) ** 2)
        sweep = body * noise(110, 850) + 0.52 * body**3 * noise(850, 7800)
        side = (0.5 - u) * 3 * sweep + 0.24 * body * noise(450, 4600)
        return sweep, side

    if effect == "impact":
        # Integral of an exponential pitch drop from 180 to 52 Hz.
        body = sine(52 * t + 6.4 * (1 - np.exp(-20 * t))) * np.exp(-5 * u)
        crack = noise(1100, 9100) * np.exp(-90 * t)
        return body + 0.37 * crack, 0.17 * noise(180, 1200) * np.exp(-9 * u)

    if effect == "riser":
        cycles = 110 * len(t) / _RATE * np.expm1(u * math.log(16)) / math.log(16)
        swell = u**1.6 * (sine(cycles) + 0.45 * sine(2 * cycles))
        swell += 0.75 * u**3 * noise(380, 9600)
        return swell, 0.36 * u**2 * noise(670, 6200)

    if effect == "click":
        strike = (noise(1700, 12000) + sine(2350 * t)) * np.exp(-530 * t)
        release = np.maximum(0, t - min(0.022, len(t) / _RATE * 0.55))
        return strike + 0.45 * sine(1420 * release) * np.exp(-360 * release), 0.1 * strike

    if effect == "chime":
        mid = np.zeros_like(t)
        side = noise(2400, 8800) * np.exp(-150 * t) * 0.14
        for ratio, gain in ((1, 1), (2.73, 0.42), (5.12, 0.19), (8.1, 0.07)):
            phase = 880 * ratio * t + rng.random()
            amp = gain * np.exp(-u * (3.6 + ratio))
            mid += amp * sine(phase)
            side += 0.22 * amp * sine(phase + 0.9 * t)
        return mid, side

    if effect == "room":
        air = 0.85 + 0.15 * sine(0.24 * t + rng.random())
        return noise(52, 360) * air + 0.24 * noise(360, 4400), 0.39 * noise(220, 2100)

    if effect == "rain":
        bed = 0.56 * noise(420, 8600) + 0.27 * noise(100, 1200)
        left, right = _rain(rng, len(t)), _rain(rng, len(t))
        return bed + (left + right) / 2, 0.48 * noise(800, 9900) + (left - right) / 2

    gust = 0.5 + 0.3 * sine(0.27 * t + rng.random()) + 0.19 * sine(0.63 * t + rng.random())
    mid = (0.24 + gust) * noise(42, 240) + 0.36 * gust**2 * noise(480, 4900)
    return mid, 0.44 * gust * noise(185, 1800)


def synth_effect(effect: str, seconds: float | None = None, seed: int = 0) -> np.ndarray:
    """Render one effect as (frames, 2) float audio at 48 kHz with headroom."""
    if not isinstance(effect, str) or effect not in EFFECTS:
        raise ValueError(f"Unknown sound effect. Choose from {', '.join(EFFECTS)}")
    if type(seed) is not int or seed < 0:
        raise ValueError("seed must be a nonnegative integer")
    preset = EFFECTS[effect]
    if seconds is None:
        seconds = preset["seconds"]
    if type(seconds) not in (float, int) or not 0.02 <= seconds <= 30:
        raise ValueError("seconds must be between 0.02 and 30")
    size = round(seconds * _RATE)
    index = np.arange(size)
    mid, side = _layers(effect, np.random.default_rng(seed), index / _RATE, index / size)
    audio = np.column_stack((mid + side, mid - side))
    # A mechanical transient needs a much shorter attack than an ambience bed.
    attack = {"click": 12, "impact": 48, "chime": 120}.get(effect, 1200)
    for signal, length in ((audio, attack), (audio[::-1], 1200)):
        n = min(length, size // 4)
        signal[:n] *= np.sin(np.linspace(0, math.pi / 2, n))[:, None] ** 2
    audio *= 10 ** (preset["peak_dbfs"] / 20) / np.max(np.abs(audio))
    return audio
