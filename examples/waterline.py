"""A 32-second edit of SJTU's aerial film. Run in a fresh output directory.

python waterline.py aerial.mp4 NotoSerifCJK-Regular.ttc
The source is listed as Aerial Footage of SJTU at https://global.sjtu.edu.cn/file/video
No source video or third-party font is distributed with this example.
"""

import argparse
import hashlib
from fractions import Fraction
from pathlib import Path

from openscissors import Asset, Clip, Project, Sequence, Track
from openscissors.media import probe, render
from openscissors.scoring.audio_io import write_audio_file
from openscissors.scoring.clock import TempoEvent, TempoMap
from openscissors.scoring.midi import export_midi_file
from openscissors.scoring.models import Note, Pitch, Score, Voice
from openscissors.scoring.performance import generate_performance
from openscissors.scoring.render import (
    build_render_plan,
    default_mix_session,
    render_plan_audio,
)
from openscissors.store import Store

SOURCE = "https://global.sjtu.edu.cn/storage/file/2023/06/3eabce8b81fea17698e5991660bfe229.mp4"
DIGEST = "567289c21c471b88668d1d6430f15df0a2e188b70ac0b4c725138287dcd6ec5d"
FPS = 30
BEAT = 24  # 75 quarter notes per minute at 30 fps


def voice(name, events):
    notes = []
    for onset, length, pitches, velocity in events:
        for i, token in enumerate(pitches.split()):
            pitch = Pitch(step=token[0], octave=int(token[-1]), alter=int("#" in token))
            notes.append(
                Note(
                    id=f"{name}-{len(notes)}",
                    onset=Fraction(onset),
                    duration=Fraction(length),
                    pitch=pitch,
                    velocity=velocity - i * 5,
                )
            )
    return Voice(id=name, instrument=f"osc.{name}", notes=notes)


def music():
    # The call returns above the single scull, one octave higher.
    piano = voice(
        "piano",
        [
            (0, 3, "D3 A3", 53),
            (0.5, 2, "E4", 62),
            (1.5, 2, "A4", 63),
            (3, 1, "F#4", 52),
            (4, 3, "G2 D3", 52),
            (4.5, 2, "B3", 48),
            (6, 2, "D4 A4", 54),
            (8, 3, "B2 F#3", 59),
            (9, 2, "D4", 53),
            (10, 1, "E4", 55),
            (11, 1, "F#4", 54),
            (12, 3, "A2 E3", 62),
            (13, 1, "B3", 50),
            (14, 1, "E4", 56),
            (15.5, 0.5, "C#4", 51),
            (16, 3, "G2 D3 B3", 60),
            (17.5, 1, "D4", 56),
            (18, 2, "A4", 64),
            (19, 1, "G4", 52),
            (20, 3, "F#2 A3", 62),
            (21, 2, "E4", 57),
            (22, 2, "D4 F#4", 59),
            (24, 3, "E2 B2", 65),
            (24.5, 2, "G3", 56),
            (25.5, 1, "B3", 58),
            (26, 2, "D4", 54),
            (27.5, 1, "F#4", 54),
            (28, 3, "A2 E3", 55),
            (29, 2, "B3 D4", 48),
            (31, 1, "C#4", 43),
            (32, 3, "G2 D3", 51),
            (33, 2, "B3", 45),
            (34, 2, "A4", 48),
            (36, 3, "D3 A3", 49),
            (36.5, 3, "E4 F#4", 41),
            (37, 2, "A4", 35),
        ],
    )
    harp = voice(
        "harp",
        [
            (2, 2, "D5", 36),
            (5, 2, "F#4", 39),
            (7.5, 1, "E5", 31),
            (10.5, 1, "A4", 38),
            (12, 1, "A4", 48),
            (13, 1, "E5", 43),
            (14, 1, "B4", 44),
            (15, 1, "A4", 42),
            (16.5, 1, "G4", 42),
            (17, 1, "B4", 41),
            (18.5, 1, "D5", 42),
            (19.5, 1, "A4", 40),
            (20.5, 1, "D5", 42),
            (21.5, 1, "A4", 41),
            (22.5, 1, "F#4", 43),
            (23.5, 1, "A4", 37),
            (24.5, 2, "E5", 43),
            (25.5, 2, "A5", 41),
            (27, 1, "F#5", 38),
            (28.5, 2, "E5", 34),
            (30, 2, "A4", 31),
            (32.5, 2, "D5", 35),
            (35, 1, "B4", 31),
            (36, 3, "D5", 37),
        ],
    )
    score = Score(
        id="waterline",
        title="Waterline",
        length=40,
        tempo=TempoMap(events=[TempoEvent(at=0, bpm=75)]),
        voices=[piano, harp],
    )
    perf = generate_performance(score, seed=17, velocity=0.025, duration=0.018)
    plan = build_render_plan(
        score,
        perf,
        plan_id="lake",
        sample_rate=48000,
        session=default_mix_session(["piano", "harp"], session_id="duet"),
    )
    result = render_plan_audio(plan, seed=17)
    Path("score.json").write_text(score.model_dump_json(indent=2), encoding="utf8")
    export_midi_file("Waterline.mid", score, perf)
    write_audio_file("Waterline.wav", result.master)


def keys(channel, *points):
    return [dict(channel=channel, frame=f, value=v, ease="smooth") for f, v in points]


def build(source, font, lettering=None, script_font=None):
    if hashlib.sha256(source.read_bytes()).hexdigest() != DIGEST:
        raise ValueError(f"Use the original 30 fps aerial film from {SOURCE}")
    music()
    assets = [
        probe("aerial", source).model_copy(update={"path": str(source)}),
        probe("duet", "Waterline.wav").model_copy(update={"path": "Waterline.wav"}),
    ]
    layers = {
        name: []
        for name in ("Picture", "Left", "Center", "Right", "Shade", "Brush", "Titles", "Score")
    }

    def add(track, name, asset, start, end, frame=0, **fields):
        layers[track].append(
            Clip(
                id=name,
                asset=asset,
                span=dict(start=start * BEAT, end=end * BEAT),
                source_in=Fraction(frame, FPS),
                **fields,
            )
        )

    grade = dict(contrast=1.055, saturation=0.86, temperature=0.035)

    def shot(name, start, end, frame, **picture):
        add("Picture", name, "aerial", start, end, frame, picture=dict(grade=grade, **picture))

    shot("reflection", 0, 4, 1319, keys=keys("opacity", (0, 0.52), (18, 1)))
    shot("island", 4, 8, 1216)
    shot("clock", 8, 12, 1661)
    # Cut three distinct moving windows on consecutive harp attacks.
    shot("stadium", 12, 16, 1768)
    for i, (track, frame, center) in enumerate(
        [("Left", 1986, 0.47), ("Center", 765, 0.54), ("Right", 2542, 0.52)]
    ):
        add(
            track,
            track.lower(),
            "aerial",
            12 + i,
            16,
            frame,
            picture=dict(
                grade=grade, x=(i + 0.5) / 3, crop=(center - 0.167, 0, center + 0.167, 1)
            ),
        )
    shot("roof", 16, 18, 673)
    shot("court", 18, 20, 2033)
    shot("bridge", 20, 24, 2099)
    shot("pair", 24, 28, 2209)
    shot("single", 28, 32, 2318)
    shot("last-light", 32, 36, 2764)
    # Cover the baked-in vertical caption with moving foliage from the same shot.
    # Keep the original framing and fade the patch once the source text clears.
    add(
        "Right",
        "foliage",
        "aerial",
        32,
        35,
        2764,
        picture=dict(
            grade=grade,
            x=0.5 + 83 / 1706,
            y=0.5 + 14 / 720,
            mask=dict(
                shape="rectangle",
                x=1573 / 1706,
                y=552 / 720,
                width=86 / 1706,
                height=310 / 720,
                feather=0.034,
            ),
            keys=keys("opacity", (0, 1), (57, 1), (71, 0)),
        ),
    )
    shot("dusk", 36, 40, 3097, keys=keys("opacity", (0, 1), (20, 0.62), (74, 0.45), (95, 0)))

    # Hold the type against bright clouds without darkening the whole frame.
    assets.append(
        Asset(
            id="ink",
            kind="card",
            card=dict(box=(0, 0.22, 1, 0.78), radius=0, gradient=("#081C2B00", "#081C2BB5")),
        )
    )
    add(
        "Shade",
        "shade",
        "ink",
        0,
        4,
        picture=dict(keys=keys("opacity", (0, 0.75), (18, 1), (76, 1), (95, 0))),
    )

    def card(name, start, end, x, y, lines, centered=False):
        assets.append(
            Asset(
                id=name,
                kind="card",
                card=dict(
                    box=(
                        x,
                        y,
                        0.375 if name == "opening" and centered else 0.75,
                        min(0.3, 1 - y),
                    ),
                    radius=0,
                    padding=0,
                    fill="#00000000",
                    lines=[
                        dict(
                            text=t,
                            size=size,
                            font_file=str(
                                script_font if t == "OpenScissors" and script_font else font
                            ),
                            align="center" if centered else "left",
                            color="#FFFDF1",
                            leading=1.42,
                        )
                        for t, size in lines
                    ],
                ),
            )
        )
        add(
            "Titles",
            f"title-{name}",
            name,
            start,
            end,
            picture=dict(keys=keys("opacity", (0, 0), (15, 1), (75, 1), (95, 0))),
        )

    if lettering:
        assets.append(probe("brush", lettering).model_copy(update={"path": str(lettering)}))
        for name, start, x, y, scale in (
            ("opening", 0, 0.208, 0.461, 0.50),
            ("closing", 36, 0.50, 0.411, 0.49),
        ):
            add(
                "Brush",
                f"brush-{name}",
                "brush",
                start,
                start + 4,
                picture=dict(
                    x=x,
                    y=y,
                    scale=scale,
                    keys=keys("opacity", (0, 0), (14, 0.96), (74, 0.96), (95, 0)),
                ),
            )
        card(
            "opening", 0, 4, 0.208 - 0.375 / 2, 0.756, [("上  海  交  通  大  学", 0.033)], True
        )
        card(
            "closing",
            36,
            40,
            0.125,
            0.714,
            [("OpenScissors", 0.078), ("剪辑与配乐    /    影像取自《航拍交大》", 0.03)],
            True,
        )
    else:
        card("opening", 0, 4, 0.071, 0.59, [("水  线", 0.102), ("上 海 交 通 大 学", 0.033)])
        card(
            "closing",
            36,
            40,
            0.071,
            0.63,
            [("OpenScissors", 0.066), ("剪辑与配乐    /    影像取自《航拍交大》", 0.033)],
        )
    add("Score", "piano-harp", "duet", 0, 40, mix=dict(fade_out=30))
    seq = Sequence(
        id="main",
        width=1706,
        height=720,
        fps=FPS,
        lufs=-17,
        background="#10181C",
        tracks=[
            Track(id=k, kind="audio" if k == "Score" else "video", clips=v)
            for k, v in layers.items()
        ],
        markers=[
            dict(id=f"bar-{i + 1}", at=i * 4 * BEAT, kind="beat", text=f"Bar {i + 1}")
            for i in range(10)
        ],
    )
    return Project(assets=assets, sequences=[seq])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("font", type=Path)
    parser.add_argument("--lettering", type=Path, help="Transparent Waterline title art")
    parser.add_argument("--script-font", type=Path, help="Font for the English signature")
    args = parser.parse_args()
    store = Store("project.osc.json")
    if any(
        Path(f).exists()
        for f in (
            "project.osc.json",
            "score.json",
            "Waterline.mid",
            "Waterline.wav",
            "Waterline.mp4",
        )
    ):
        parser.error("Choose a fresh output directory")
    store.create(build(args.source, args.font, args.lettering, args.script_font))
    render(store.load(), "main", "Waterline.mp4", segmented=False)
