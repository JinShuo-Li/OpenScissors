"""Original, editable underscore sketches for the built-in instruments."""

from fractions import Fraction

from .clock import TempoEvent, TempoMap
from .models import Chord, KeySignature, Note, Performance, Pitch, Score, Voice
from .performance import generate_performance


def _preset(bpm, key, players, changes, brief):
    return {
        "bpm": bpm,
        "key": key,
        "meter": "4/4",
        "instruments": ["osc." + name for name in players.split()],
        "progression": changes.split(),
        "brief": brief,
    }


STYLES = {
    "documentary": _preset(
        76,
        "C major",
        "piano harp",
        "C Em F C Am Dm G C",
        "Natural history or interviews. Sparse piano calls leave gaps for speech.",
    ),
    "cinematic": _preset(
        96,
        "A minor",
        "strings horn contrabass drums",
        "Am F C G Dm F E7 Am",
        "A reveal. Low bow pulses accelerate into a horn answer and a final downbeat.",
    ),
    "lofi": _preset(
        82,
        "C major",
        "electric-piano bass drums",
        "Dm7 G7 Cmaj7 Am7 Fmaj7 Dm7 G7 Cmaj7",
        "A walking montage. Late hats, soft backbeats and offbeat electric piano.",
    ),
    "ambient": _preset(
        60,
        "C major",
        "synth-pad harp",
        "Cadd9 Fmaj7 Am7 Em7 Fmaj7 Dm7 Gsus4 Cadd9",
        "Aerials and slow transitions. Staggered pad entrances and isolated harp harmonies.",
    ),
    "chamber": _preset(
        108,
        "A minor",
        "violin viola cello",
        "Am Em F C Dm Am E7 Am",
        "Intimate string trio. The violin and viola exchange a short rising figure.",
    ),
    "electronic": _preset(
        124,
        "A minor",
        "synth-lead bass drums",
        "Am C G Dm F C E7 Am",
        "Kinetic graphics. A syncopated lead and offbeat bass over a four-beat kick.",
    ),
}

_QUALITY = {
    "": "maj",
    "m": "min",
    "m7": "min7",
    "7": "dom7",
    "maj7": "maj7",
    "add9": "add9",
    "sus4": "sus4",
}


def style_score(
    style: str, bars: int = 8, bpm: int | None = None, seed: int = 0
) -> tuple[Score, Performance]:
    """Build a 4/4 cue. Reserve the final two bars for a cadence on any length."""
    if not isinstance(style, str) or style not in STYLES:
        raise ValueError(f"Unknown score style: {style}")
    spec = STYLES[style]
    if bpm is None:
        bpm = spec["bpm"]
    for name, value, low, high in (
        ("bars", bars, 1, 32),
        ("bpm", bpm, 48, 180),
        ("seed", seed, 0, 2**31 - 1),
    ):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}")

    parts = {name.removeprefix("osc."): [] for name in spec["instruments"]}
    chords = []
    progression = spec["progression"]

    for bar in range(bars):
        remaining = bars - bar
        ending = remaining == 1
        name = progression[-remaining if remaining <= 2 else bar % len(progression)]
        root = Pitch.parse(name[0] + "2").pitch_class
        chord = Chord(
            id=f"h{bar + 1}", at=4 * bar, duration=4, root=root, quality=_QUALITY[name[1:]]
        )
        chords.append(chord)
        # Place the bass between F2 and E3. Keep the upper parts close to middle C.
        bass = 36 + root + (12 if root < 5 else 0)
        top = bass + 12
        third, fifth = top + chord.intervals()[1], top + 7
        reply = bar % 2
        lift = round(12 * bar / max(1, bars - 1)) if not ending else 0

        # Twelve ticks per quarter allow triplets and sixteenths without rounding.
        def play(part, tick, length, velocity, *pitches, bar=bar):
            notes = parts[part]
            for i, pitch in enumerate(pitches):
                notes.append(
                    Note(
                        id=f"{part}-{bar + 1}-{tick}-{pitch}",
                        onset=4 * bar + Fraction(tick, 12),
                        duration=Fraction(length, 12),
                        pitch=Pitch.from_midi(pitch),
                        velocity=velocity - 3 * i,
                    )
                )

        if style == "documentary":
            play("piano", 0, 42, 54, bass, bass + 7)
            play("piano", 6, 30, 57 + lift, third)
            if not ending:
                play("piano", 18 if reply else 27, 16, 51, fifth if reply else top + 12)
            if reply or ending:
                play("harp", 12 if ending else 30, 17, 42, top + 12 if ending else fifth + 12)
        elif style == "cinematic":
            play("contrabass", 0, 42, 75 + lift, bass - 12)
            step = 48 if ending else (6 if bar * 2 >= bars else 12)
            for tick in range(0, 48, step):
                play("strings", tick, step - 2, 62 + lift - (tick % 12), top, third, fifth)
            play("drums", 0, 4, 84 + lift, 36)
            if not ending:
                play("drums", 36, 4, 60 + lift, 41)
            if reply or ending or bar * 2 >= bars:
                play("horn", 0, 40 if ending else 18, 70 + lift, top if ending else fifth)
                if not ending:
                    play("horn", 24, 22, 65 + lift, third)
        elif style == "lofi":
            voicing = (third, top + chord.intervals()[3], top + 14)
            play("electric-piano", 0 if ending else 7, 40 if ending else 14, 59, *voicing)
            play("bass", 0, 39 if ending else 16, 69, bass - 12)
            play("drums", 0, 3, 78, 36)
            if not ending:
                play("electric-piano", 31, 11, 51, *voicing)
                play("bass", 19, 8, 57, bass - 5)
                play("bass", 36, 9, 60, bass)
                play("drums", 19 if reply else 24, 3, 65, 36)
                for tick in (12, 36):
                    play("drums", tick, 3, 62, 38)
                for tick in (0, 7, 12, 19, 24, 31, 36, 43):
                    play("drums", tick, 2, 35 if tick % 12 else 48, 42)
        elif style == "ambient":
            for i, interval in enumerate(chord.intervals()):
                tick = i * 4
                play("synth-pad", tick, 48 - tick, 43 + lift - i * 2, top + interval)
            play(
                "harp", 9 if reply else 21, 23, 41, top + 12 if ending or reply else fifth + 12
            )
        elif style == "chamber":
            play("cello", 0, 43 if ending else 21, 65, bass)
            if not ending:
                play("cello", 24, 20, 54, bass + 7)
            lead, answer = ("viola", "violin") if reply else ("violin", "viola")
            register = 0 if reply else 12
            if ending:
                play("viola", 0, 42, 52, third)
                play("violin", 0, 42, 61, top + 12)
            else:
                for tick, length, pitch in (
                    (0, 8, top),
                    (9, 3, third),
                    (12, 11, fifth),
                    (24, 21, third),
                ):
                    play(lead, tick, length, 66 + lift - tick // 2, pitch + register)
                play(answer, 0, 20, 48, third + 12 - register)
                play(answer, 24, 10, 52, fifth + 12 - register)
                play(answer, 36, 10, 58, top + 12 - register)
        else:  # electronic
            play("drums", 0, 3, 88, 36)
            if ending:
                play("bass", 0, 24, 75, bass - 12)
                play("synth-lead", 0, 20, 68, top + 12)
            else:
                for tick in (0, 12, 24, 36):
                    if tick:
                        play("drums", tick, 3, 83, 36)
                    if tick in (12, 36):
                        play("drums", tick, 3, 70, 38)
                    play("drums", tick + 6, 3, 56, 42)
                    play("bass", tick + 6, 5, 71, bass - 12)
                for tick, pitch in zip(
                    (0, 9, 18, 27, 33, 42),
                    (top, fifth, third, top + 12, fifth, third if reply else top),
                    strict=True,
                ):
                    play("synth-lead", tick, 4, 63 + lift, pitch)

    voices = [
        Voice(
            id=part,
            name=part.replace("-", " ").title(),
            instrument=f"osc.{part}",
            percussion=part == "drums",
            drum_kit="standard" if part == "drums" else None,
            clef={
                "drums": "percussion",
                "bass": "bass",
                "contrabass": "bass",
                "cello": "bass",
                "viola": "alto",
            }.get(part, "treble"),
            notes=sorted(notes, key=lambda n: n.onset),
        )
        for part, notes in parts.items()
    ]
    key = KeySignature(tonic=9, mode="minor") if spec["key"] == "A minor" else KeySignature()
    score = Score(
        id=f"style-{style}",
        title=style.title(),
        key=key,
        length=4 * bars,
        voices=voices,
        chords=chords,
        tempo=TempoMap(events=[TempoEvent(bpm=bpm)]),
    )
    return score, generate_performance(
        score,
        seed=seed,
        velocity=0.028,
        vibrato_voices=("violin", "viola", "cello"),
        vibrato_depth_cents=9,
    )
