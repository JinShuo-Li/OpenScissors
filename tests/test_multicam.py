from fractions import Fraction

import numpy as np

from openscissors.edit import apply
from openscissors.multicam import Multicam, correlate


def test_audio_sign_and_switch(project):
    x = np.random.default_rng(7).normal(size=10000)
    lag, confidence = correlate(x, np.pad(x, (80, 0)))
    assert lag == Fraction(2, 25) and confidence > 0.99
    config = Multicam(
        master="cam",
        offsets={"cam": lag},
        end=60,
        switches=[dict(at=0, angle="cam"), dict(at=30, angle="cam")],
    )
    p = apply(project, *config.edits(project))
    mic, v = p.sequence("main").tracks[-2:]
    assert len(mic.clips) == 1 and len(v.clips) == 2
    assert v.clips[1].source_in == 1 + lag
