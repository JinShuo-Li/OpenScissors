"""Build five editable projects. Generate chart sources with fixtures.py first."""

import argparse
import json
from pathlib import Path
from time import perf_counter

from openscissors import FrameRange, Project, Sequence
from openscissors.edit import apply
from openscissors.media import probe, render
from openscissors.multicam import Multicam, sync
from openscissors.store import Store


def build(root, seconds=4):
    project = Project(
        assets=[probe(f"cam{i}", root / f"cam{i}.mkv") for i in range(4)],
        sequences=[Sequence(id="main", fps=30, width=640, height=360)],
    )
    angles = [f"cam{i}" for i in range(4)]
    offsets = sync(project, root, "cam0", angles)
    print(json.dumps(offsets), flush=True)
    camera = dict(master="cam0", offsets={k: v["offset"] for k, v in offsets.items()})
    cut = seconds * 15
    interview = Multicam(
        **camera, end=2 * cut, switches=[dict(at=0, angle="cam0"), dict(at=cut, angle="cam1")]
    )
    base = apply(project, *interview.edits(project))
    track = dict(op="track", track="V2", kind="video")

    def place(asset, start, end, **fields):
        return dict(
            op="place",
            track="V2",
            clip=dict(id="detail", asset=asset, span=dict(start=start, end=end), **fields),
        )

    transition = dict(
        op="transition", track="mc.video", clip_id="mc.video.1", value=dict(frames=6)
    )
    yield "interview", apply(base, transition, track, place("cam2", 10, 40, rate=2))
    grid = Multicam(**camera, end=120, grid=True)
    yield "monitor", apply(project, *grid.edits(project))
    short = Multicam(
        **camera, end=120, switches=[dict(at=0, angle="cam0"), dict(at=60, angle="cam1")]
    )
    base = apply(project, *short.edits(project))
    yield (
        "promo",
        apply(
            base,
            track,
            place(
                "cam3",
                30,
                80,
                picture=dict(
                    grade=dict(exposure=0.25, temperature=0.15),
                    keys=[
                        dict(channel="scale", frame=0, value=1),
                        dict(channel="scale", frame=49, value=1.25, ease="smooth"),
                    ],
                ),
            ),
        ),
    )
    yield (
        "music",
        apply(
            base,
            dict(
                op="retime",
                track="mc.video",
                clip_id="mc.video.0",
                rate="1/2",
                end_rate="3/2",
                interpolation="blend",
            ),
            transition,
            dict(op="mix", track="mc.master", settings=dict(compress=True, fade_out=20)),
        ),
    )
    yield (
        "lecture",
        apply(
            base,
            track,
            place("cam1", 0, 120, picture=dict(scale=0.3, x=0.82, y=0.2)),
            dict(
                op="captions",
                styles=[dict(size=22)],
                cues=[dict(span=dict(start=10, end=90), text="Motion and time\n运动与时间")],
            ),
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--seconds", type=int, default=4, help="Interview length, at least four seconds"
    )
    args = parser.parse_args()
    for name, p in build(args.root, args.seconds):
        start = perf_counter()
        store = Store(args.root / f"{name}.osc.json")
        store.create(p)
        result = render(store.load(), "main", args.root / f"{name}.mp4")
        print(name, result.window.length, round(perf_counter() - start, 3), flush=True)
        if name == "interview":
            for i, source in enumerate(("cam2", "cam3")):
                stats = {}
                changed = apply(
                    p,
                    dict(op="replace", track="V2", clip_id="detail", asset=source, source_in=0),
                )
                render(
                    changed,
                    "main",
                    args.root / f"pass{i}.mp4",
                    root=args.root,
                    window=FrameRange(start=0, end=120),
                    preview=True,
                    stats=stats,
                )
                print("preview", i, stats, flush=True)
