"""End-to-end checks for the original 4/4 scoring sketches."""

import json

import numpy as np
import pytest

from openscissors.scoring.models import Performance, Score
from openscissors.scoring.render import build_render_plan, render_plan_audio
from openscissors.scoring.styles import STYLES, style_score


def test_six_distinct_style_signatures():
    assert set(STYLES) == {
        "documentary",
        "cinematic",
        "lofi",
        "ambient",
        "chamber",
        "electronic",
    }
    assert json.loads(json.dumps(STYLES)) == STYLES
    signatures = set()
    for name, spec in STYLES.items():
        score, perf = style_score(name)
        assert score.length == 32
        assert score.tempo.bpm_at(0) == spec["bpm"]
        assert [v.instrument for v in score.voices] == spec["instruments"]
        assert Score.model_validate_json(score.model_dump_json()) == score
        assert Performance.model_validate_json(perf.model_dump_json()) == perf
        assert (score, perf) == style_score(name)
        other_score, other_perf = style_score(name, seed=17)
        assert other_score == score
        assert other_perf.notes != perf.notes
        signatures.add(tuple(n.onset for v in score.voices for n in v.notes))
    assert len(signatures) == 6


@pytest.mark.parametrize("style", STYLES)
@pytest.mark.parametrize("bars", [1, 2, 5, 32])
def test_cadence_and_bounds(style, bars):
    score, perf = style_score(style, bars, bpm=90)
    assert score.length == 4 * bars
    assert score.tempo.bpm_at(0) == 90
    assert len(score.chords) == bars
    assert score.chords[-1].root == score.key.tonic
    assert all(v.notes for v in score.voices)
    assert {n.id for v in score.voices for n in v.notes} == {n.note_id for n in perf.notes}


@pytest.mark.parametrize("style", STYLES)
def test_can_render_a_short_phrase(style):
    score, perf = style_score(style, 2, 120)
    plan = build_render_plan(score, perf, sample_rate=16000)
    audio = render_plan_audio(plan).master
    assert audio.shape[0] >= 64000
    assert np.isfinite(audio).all()
    assert np.max(np.abs(audio)) > 0.0001


@pytest.mark.parametrize(
    "args",
    [
        {"style": "unknown"},
        {"bars": 0},
        {"bars": 33},
        {"bars": True},
        {"bars": 2.5},
        {"bpm": 47},
        {"bpm": 181},
        {"bpm": "80"},
        {"seed": -1},
        {"seed": 2**31},
    ],
)
def test_invalid_style_inputs(args):
    with pytest.raises(ValueError):
        style_score(**{"style": "chamber", **args})
