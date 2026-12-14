import array
import shutil
import subprocess
from fractions import Fraction

import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.edit import AddTrack, Place, Register, apply
from openscissors.media import probe, render

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


def ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)])


@pytest.fixture
def cut(tmp_path):
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, hz in [("red", 440), ("blue", 880)]:
        path = tmp_path / f"{name} source.mkv"
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={name}:s=64x48:r=24:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate=48000:duration=2",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            path,
        )
        p = apply(p, Register(asset=probe(name, path)))
    return apply(
        p,
        AddTrack(track="bottom", kind="video"),
        AddTrack(track="top", kind="video"),
        AddTrack(track="mic", kind="audio"),
        Place(
            track="bottom", clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 48}}
        ),
        Place(
            track="top",
            clip={"id": "insert", "asset": "blue", "span": {"start": 12, "end": 24}},
        ),
        Place(
            track="mic", clip={"id": "main", "asset": "red", "span": {"start": 0, "end": 48}}
        ),
    )


def colors(path):
    pixels = ffmpeg("-i", path, "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
    return "".join(
        "R" if r > 180 else "B" if b > 180 else "_"
        for r, g, b in zip(*[iter(pixels)] * 3, strict=True)
    )


def test_opaque_insert_keeps_main_mic_and_exact_frame_count(cut, tmp_path):
    path = tmp_path / "cut.mp4"
    render(cut, "main", path)
    assert colors(path) == "R" * 12 + "B" * 12 + "R" * 24
    pcm = array.array(
        "h", ffmpeg("-i", path, "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
    )
    for i in (4800, 28800, 62400):
        crossings = sum(pcm[j] <= 0 < pcm[j + 1] for j in range(i, i + 9600))
        assert crossings == pytest.approx(88, abs=2)
    with pytest.raises(FileExistsError):
        render(cut, "main", path)


def test_window_matches_export(cut, tmp_path):
    path = tmp_path / "preview.mp4"
    result = render(cut, "main", path, window=FrameRange(start=6, end=30))
    assert result.video[0].source_in == Fraction(1, 4)
    assert colors(path) == "R" * 6 + "B" * 12 + "R" * 6
    import av

    with av.open(str(path)) as file:
        video = file.streams.video[0]
        assert video.frames == 24
        assert video.duration * video.time_base == 1
        assert video.average_rate == 24


def test_fractional_rate_with_picture_gap_and_no_audio(tmp_path):
    source = tmp_path / "gap.mkv"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=64x48:r=30:d=2", "-c:v", "ffv1", source)
    seq = Sequence(id="main", fps="30000/1001", width=64, height=48)
    p = apply(
        Project(sequences=[seq]),
        Register(asset=probe("source", source)),
        AddTrack(track="V", kind="video"),
        Place(
            track="V", clip={"id": "clip", "asset": "source", "span": {"start": 5, "end": 20}}
        ),
    )
    path = tmp_path / "gap.mp4"
    render(p, "main", path)
    assert colors(path) == "_" * 5 + "R" * 15
    pcm = ffmpeg("-i", path, "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
    assert pcm and not any(pcm)


def test_catalog_relink_and_proxy(cut, tmp_path):
    from openscissors.library import catalog, ingest, proxy, relink

    a = cut.asset("red")
    assert a.info.fps == 24
    shutil.copyfile(a.path, tmp_path / "copy.mkv")
    edits = ingest(tmp_path, tags=("rush",))
    assert len(catalog(apply(Project(), *edits), tmp_path, "rush")["duplicates"]) == 1
    with pytest.raises(ValueError, match="Content changed"):
        relink(a, cut.asset("blue").path)
    link = relink(a, tmp_path / "copy.mkv")
    update = proxy(link.asset, tmp_path, height=24)
    assert probe("test", tmp_path / update.asset.proxy).info.height == 24


def test_audio_bus_duck_tempo_and_master(cut, tmp_path):
    p = apply(
        cut,
        dict(op="track", track="music", kind="audio"),
        dict(
            op="place",
            track="music",
            clip=dict(id="song", asset="blue", span=dict(start=0, end=24), rate=2),
        ),
        dict(
            op="mix",
            track="music",
            duck_by="mic",
            settings=dict(gain_db=-6, pan=-1, eq=[1, -1, 1], fade_out=5),
        ),
        dict(op="mix", settings=dict(limit=True, compress=True)),
    )
    path = tmp_path / "mix.mp4"
    render(p, "main", path, window=FrameRange(start=6, end=18))
    pcm = array.array("h", ffmpeg("-i", path, "-vn", "-f", "s16le", "-"))
    assert sum(map(abs, pcm[::2])) > sum(map(abs, pcm[1::2])) > 0


def test_preview_reuses_regions_after_local_edit(cut, tmp_path):
    from openscissors.video import frames

    seq = cut.sequence("main")
    p = apply(
        cut,
        dict(
            op="place",
            track="bottom",
            clip=dict(id="tail", asset="blue", span=dict(start=48, end=72)),
        ),
    )
    stats = {}
    window = FrameRange(start=0, end=72)

    def preview(p):
        return list(frames(p, p.sequence("main"), window, tmp_path, True, stats))

    original = preview(p)
    assert stats["misses"] == 2
    p = apply(p, dict(op="replace", clip_id="tail", track="bottom", asset="red", source_in=0))
    assert preview(p)[-1] != original[-1]
    assert stats == dict(hits=1, misses=1)
    assert seq.duration_frames == 48


def test_real_handles_layer_and_grade(cut, tmp_path):
    from openscissors.video import frames

    ops = [
        dict(op="remove", track="top", clip_id="insert"),
        dict(op="trim", track="bottom", clip_id="base", span=dict(start=0, end=24)),
        dict(
            op="place",
            track="bottom",
            clip=dict(id="next", asset="blue", span=dict(start=24, end=48)),
        ),
    ]
    fade = dict(op="transition", track="bottom", clip_id="next", value=dict(frames=6))
    with pytest.raises(ValueError, match="handles"):
        apply(cut, *ops, fade)
    p = apply(cut, *ops, dict(op="slip", track="bottom", clip_id="next", seconds="1/2"), fade)

    def rgb(p, start, end):
        return list(frames(p, p.sequence("main"), FrameRange(start=start, end=end), tmp_path))

    pixels = rgb(p, 21, 27)
    assert all(a[0] > b[0] and a[2] < b[2] for a, b in zip(pixels, pixels[1:], strict=False))
    assert rgb(p, 24, 25) == pixels[3:4]
    pip = dict(
        scale=0.5, grade=dict(saturation=0), keys=[dict(channel="opacity", frame=0, value=0.5)]
    )
    q = apply(cut, dict(op="picture", track="top", clip_id="insert", settings=pip))
    image = rgb(q, 12, 13)[0]
    assert image[0] > 200 and 100 < image[(24 * 64 + 32) * 3] < 180


def test_motion_tracking_returns_editable_mask(tmp_path):
    from openscissors.tracking import track_region

    path = tmp_path / "pan.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=black:size=160x100:r=10:d=1",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=36x36:r=10:d=1",
        "-filter_complex",
        "overlay=x=20+3*n:y=30",
        "-c:v",
        "ffv1",
        path,
    )
    p = apply(
        Project(sequences=[Sequence(id="main", fps=10)]),
        Register(asset=probe("pan", path)),
        AddTrack(track="v", kind="video"),
        Place(track="v", clip=dict(id="p", asset="pan", span=dict(start=0, end=10))),
    )
    result = track_region(p, tmp_path, "main", "v", "p", (0.125, 0.3, 0.25, 0.4))
    clip = apply(p, *result["operations"]).sequence("main").tracks[0].clips[0]
    assert result["lost_at"] is None
    assert clip.picture.keys[-2].value == pytest.approx(0.42, abs=0.04)


def test_optional_views_and_stems(cut, tmp_path):
    from openscissors.inspection import inspect

    window = FrameRange(start=12, end=24)
    for kind in ("peek", "sheet", "scopes", "listen"):
        path = tmp_path / (kind + (".wav" if kind == "listen" else ".png"))
        inspect(cut, tmp_path, kind, path, window=window, solo="mic")
        assert path.stat().st_size > 50
    measured = inspect(cut, tmp_path, "measure")
    assert -40 < float(measured["lufs"]) < -5


def test_nested_sequence_cache_and_cycles(cut, tmp_path):
    p = apply(
        cut,
        dict(
            op="sequence",
            value=dict(
                id="parent",
                fps=24,
                width=64,
                height=48,
                tracks=[
                    dict(
                        id="v",
                        kind="video",
                        clips=[
                            dict(
                                id="nest", asset="main", nested=True, span=dict(start=0, end=24)
                            )
                        ],
                    )
                ],
            ),
        ),
    )
    with pytest.raises(ValueError, match="cycle"):
        apply(
            p,
            dict(
                op="place",
                track="top",
                clip=dict(id="loop", asset="parent", nested=True, span=dict(start=25, end=26)),
            ),
        )
    render(p, "parent", tmp_path / "nest.mp4", root=tmp_path)
    assert colors(tmp_path / "nest.mp4") == "R" * 12 + "B" * 12
    assert len(list((tmp_path / ".osc" / "nested").glob("*.mkv"))) == 1


def test_native_cut_graph_is_reserved_for_aligned_cfr(cut, tmp_path):
    from openscissors.native import eligible
    from openscissors.plan import plan

    seq = cut.sequence("main")
    assert eligible(cut, seq, plan(seq), tmp_path)
    p = apply(cut, dict(op="retime", clip_id="insert", track="top", rate=0))
    seq = p.sequence("main")
    assert not eligible(p, seq, plan(seq), tmp_path)


def test_transparent_overlay_and_proxy(cut, tmp_path):
    from openscissors.library import proxy
    from openscissors.video import frames

    path = tmp_path / "title.mov"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=lime@0.5:s=64x48:r=24:d=1,format=yuva444p10le",
        "-c:v",
        "prores_ks",
        "-profile:v",
        "4444",
        path,
    )
    title = probe("title", path)
    assert title.info.alpha
    p = apply(
        cut,
        Register(asset=title),
        dict(op="replace", track="top", clip_id="insert", asset="title", source_in=0),
        proxy(title, tmp_path, 48),
    )
    for cached in (False, True):
        rgb = next(
            frames(p, p.sequence("main"), FrameRange(start=12, end=13), tmp_path, cached)
        )
        assert 115 < rgb[0] < 140 and 115 < rgb[1] < 140 and rgb[2] < 10
    out = tmp_path / "mixed.mp4"
    render(p, "main", out, window=FrameRange(start=12, end=16))
    pixel = ffmpeg(
        "-i",
        out,
        "-frames:v",
        "1",
        "-vf",
        "scale=1:1",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    )
    assert 110 < pixel[0] < 150 and 110 < pixel[1] < 150


def test_native_inset_keeps_underlay_and_exclusive_end(cut, tmp_path):
    import av

    from openscissors.native import eligible
    from openscissors.plan import plan

    p = apply(
        cut,
        dict(
            op="picture",
            track="top",
            clip_id="insert",
            settings=dict(scale=0.5, x=0.75, y=0.75),
        ),
    )
    seq = p.sequence("main")
    window = FrameRange(start=11, end=25)
    assert eligible(p, seq, plan(seq, window), tmp_path)
    render(p, "main", tmp_path / "native.mp4", window=window)
    with av.open(str(tmp_path / "native.mp4")) as f:
        pixels = [frame.to_ndarray(format="rgb24") for frame in f.decode(video=0)]
    assert len(pixels) == 14
    assert all(im[5, 5, 0] > 210 for im in pixels)
    assert [i for i, im in enumerate(pixels) if im[36, 48, 2] > 210] == list(range(1, 13))
