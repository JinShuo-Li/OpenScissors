import hashlib
import os
import shutil
import subprocess
import threading
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.cache import active_job, gc, inventory
from openscissors.captions import Cue
from openscissors.edit import (
    AddTrack,
    Captions,
    Crossfade,
    Mixdown,
    Place,
    Register,
    UpdateAsset,
    Visual,
    apply,
)
from openscissors.effects import Card, CardText, Grade, Picture, Transition
from openscissors.media import probe, render
from openscissors.model import Asset, Clip, Track
from openscissors.preview import (
    SegmentCache,
    audio_dependencies,
    default_segment_settings,
    encoded_segment_settings,
    render_delivery_reuse,
    render_with_reuse,
    reuse_plan,
    segment_key,
    segment_safety,
)
from openscissors.segmented import partition
from openscissors.sound import Mix
from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)

KINDS = {"span", "codec", "keyframes", "timebase", "audio_continuity", "effect_boundaries", "captions"}


def ffmpeg(*args):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)]
    )


def raw_frames(path):
    import av

    chunks = []
    with av.open(str(path)) as container:
        for frame in container.decode(video=0):
            chunks.append(frame.to_ndarray(format="rgb24").tobytes())
    return np.frombuffer(b"".join(chunks), dtype=np.uint8).astype(np.int16)


def raw_audio(path, rate=48000):
    import av

    chunks = []
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1).tobytes())
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1).tobytes())
    return np.frombuffer(b"".join(chunks), dtype=np.int16).astype(np.int32)


def mean_diff(left, right):
    return float(np.abs(left - right).mean())


def probe_video(path):
    import av

    with av.open(str(path)) as file:
        stream = file.streams.video[0]
        return stream.frames, stream.average_rate


def make_media(tmp_path, name, color, hz=440, fps="24", duration="4"):
    path = tmp_path / f"{name}.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"color={color}:s=64x48:r={fps}:d={duration}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={hz}:sample_rate=48000:duration={duration}",
        "-c:v",
        "ffv1",
        "-c:a",
        "pcm_s16le",
        path,
    )
    return probe(name, path)


def _replace_restoring_stat(path, data):
    stat = path.stat()
    assert len(data) == stat.st_size
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    current = path.stat()
    assert current.st_size == stat.st_size
    assert current.st_mtime_ns == stat.st_mtime_ns


@pytest.fixture
def reuse_cut(tmp_path):
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, color, hz in [("red", "red", 440), ("blue", "blue", 880)]:
        p = apply(p, Register(asset=make_media(tmp_path, name, color, hz)))
    p = apply(
        p,
        Register(
            asset=Asset(
                id="title",
                kind="card",
                card=Card(lines=(CardText(text="Hello"),)),
            )
        ),
    )
    p = apply(
        p,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="V2", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(
            track="V1",
            clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 24}},
        ),
        Place(
            track="V1",
            clip={
                "id": "middle",
                "asset": "blue",
                "span": {"start": 24, "end": 72},
                "source_in": "0.25",
            },
        ),
        Place(
            track="V1",
            clip={
                "id": "tail",
                "asset": "blue",
                "span": {"start": 72, "end": 96},
                "source_in": "1",
            },
        ),
        Place(
            track="V2",
            clip={
                "id": "title-a",
                "asset": "title",
                "span": {"start": 0, "end": 24},
            },
        ),
        Place(
            track="V2",
            clip={
                "id": "title-b",
                "asset": "title",
                "span": {"start": 72, "end": 96},
            },
        ),
        Place(
            track="A1",
            clip={"id": "voice-a", "asset": "red", "span": {"start": 0, "end": 48}},
        ),
        Place(
            track="A1",
            clip={"id": "voice-b", "asset": "blue", "span": {"start": 48, "end": 96}},
        ),
    )
    return apply(
        p,
        Captions(
            sequence="main",
            cues=(
                Cue(span={"start": 4, "end": 20}, text="Opening"),
                Cue(span={"start": 30, "end": 60}, text="Score"),
                Cue(span={"start": 76, "end": 92}, text="End"),
            ),
        ),
    )


def title_revision(project, text="Hallo"):
    return apply(
        project,
        UpdateAsset(
            asset=Asset(
                id="title",
                kind="card",
                card=Card(lines=(CardText(text=text),)),
            )
        ),
    )


def test_segment_safety_checks_structured_reasons(reuse_cut, tmp_path):
    seq = reuse_cut.sequence("main")
    window = FrameRange(start=0, end=96)
    segments = partition(reuse_cut, seq, window, tmp_path)
    assert [(s.start, s.end, s.native) for s in segments] == [
        (0, 24, False),
        (24, 72, True),
        (72, 96, False),
    ]
    settings = default_segment_settings(seq)
    assert settings["codec"] == "ffv1" and settings["mux_audio"] is False
    safe = segment_safety(
        reuse_cut, seq, segments[1], window, tmp_path, settings=settings
    )
    assert safe["safe"] is True
    assert {check["check"] for check in safe["checks"]} == KINDS
    assert all(check["ok"] for check in safe["checks"])
    assert safe["reasons"] == []

    wrong_tb = dict(settings, timebase="1/25")
    bad_timebase = segment_safety(
        reuse_cut, seq, segments[1], window, tmp_path, settings=wrong_tb
    )
    assert bad_timebase["safe"] is False
    assert bad_timebase["blocking_checks"] == ["timebase"]
    assert "timebase" in bad_timebase["reasons"][0]["reason"]

    bad_codec = segment_safety(
        reuse_cut,
        seq,
        segments[1],
        window,
        tmp_path,
        settings=dict(settings, codec="vp9"),
    )
    assert "codec" in bad_codec["blocking_checks"]
    assert "keyframes" in bad_codec["blocking_checks"]

    encoded = encoded_segment_settings(seq, gop=24)
    bad_gop = segment_safety(
        reuse_cut,
        seq,
        segments[0],
        window,
        tmp_path,
        settings=dict(encoded, gop=0),
    )
    assert bad_gop["blocking_checks"] == ["keyframes"]
    assert "positive integer GOP" in bad_gop["reasons"][0]["reason"]
    misaligned = segment_safety(
        reuse_cut,
        seq,
        FrameRange(start=0, end=20),
        window,
        tmp_path,
        settings=encoded,
    )
    assert misaligned["safe"] is False
    assert misaligned["blocking_checks"] == ["keyframes"]
    assert "GOP" in misaligned["reasons"][0]["reason"]
    aligned = segment_safety(
        reuse_cut, seq, segments[0], window, tmp_path, settings=encoded
    )
    assert aligned["safe"] is True

    muxed = dict(settings, mux_audio=True)
    bad_audio = segment_safety(
        reuse_cut, seq, segments[0], window, tmp_path, settings=muxed
    )
    assert "audio_continuity" in bad_audio["blocking_checks"]
    audio_reason = next(
        item["reason"]
        for item in bad_audio["reasons"]
        if item["check"] == "audio_continuity"
    )
    assert "crosses segment boundary" in audio_reason

    intro_tracks = [
        Track(
            id="V1",
            kind="video",
            clips=[
                Clip(
                    id="c",
                    asset="red",
                    span=FrameRange(start=0, end=24),
                )
            ],
        )
    ]
    silent = Project(
        assets=reuse_cut.assets,
        sequences=[
            Sequence(
                id="main", width=64, height=48, fps=24, tracks=intro_tracks
            )
        ],
    )
    silent_seq = silent.sequence("main")
    silent_segment = partition(
        silent, silent_seq, FrameRange(start=0, end=24), tmp_path
    )[0]
    assert (
        segment_safety(
            silent,
            silent_seq,
            silent_segment,
            FrameRange(start=0, end=24),
            tmp_path,
            settings=muxed,
        )["safe"]
        is True
    )
    stateful = Project(
        assets=reuse_cut.assets,
        sequences=[
            Sequence(
                id="main",
                width=64,
                height=48,
                fps=24,
                master=Mix(limit=True),
                tracks=intro_tracks,
            )
        ],
    )
    stateful_seq = stateful.sequence("main")
    stateful_segment = partition(
        stateful, stateful_seq, FrameRange(start=0, end=24), tmp_path
    )[0]
    stateful_safety = segment_safety(
        stateful,
        stateful_seq,
        stateful_segment,
        FrameRange(start=0, end=24),
        tmp_path,
        settings=muxed,
    )
    assert "audio_continuity" in stateful_safety["blocking_checks"]
    assert "master mix limit" in next(
        item["reason"]
        for item in stateful_safety["reasons"]
        if item["check"] == "audio_continuity"
    )

    faded = apply(
        reuse_cut,
        Crossfade(
            track="V1",
            clip_id="middle",
            value=Transition(frames=8),
        ),
    )
    faded_seq = faded.sequence("main")
    crossing = segment_safety(
        faded,
        faded_seq,
        FrameRange(start=0, end=24),
        window,
        tmp_path,
        settings=settings,
    )
    assert "effect_boundaries" in crossing["blocking_checks"]
    assert "transition window" in next(
        item["reason"]
        for item in crossing["reasons"]
        if item["check"] == "effect_boundaries"
    )
    faded_segments = partition(faded, faded_seq, window, tmp_path)
    assert [(s.start, s.end) for s in faded_segments] == [
        (0, 20),
        (20, 24),
        (24, 28),
        (28, 72),
        (72, 96),
    ]
    for segment in faded_segments:
        report = segment_safety(
            faded, faded_seq, segment, window, tmp_path, settings=settings
        )
        if segment.start in (20, 24):
            assert report["safe"] is False
            assert "effect_boundaries" in report["blocking_checks"]
            assert "transition window [20,28) crosses segment boundary 24" in next(
                item["reason"]
                for item in report["reasons"]
                if item["check"] == "effect_boundaries"
            )
        else:
            assert report["safe"] is True, (segment, report["reasons"])

    ramp_seq = Sequence(
        id="main",
        width=64,
        height=48,
        fps=24,
        tracks=[
            Track(
                id="V1",
                kind="video",
                clips=[
                    Clip(
                        id="ramp",
                        asset="blue",
                        span=FrameRange(start=0, end=48),
                        rate=Fraction(1, 2),
                    )
                ],
            )
        ],
    )
    ramp = Project(assets=reuse_cut.assets, sequences=[ramp_seq])
    ramp_window = FrameRange(start=0, end=48)
    ramp_crossing = segment_safety(
        ramp,
        ramp_seq,
        FrameRange(start=0, end=24),
        ramp_window,
        tmp_path,
        settings=settings,
    )
    assert "effect_boundaries" in ramp_crossing["blocking_checks"]
    assert "speed ramp clip" in next(
        item["reason"]
        for item in ramp_crossing["reasons"]
        if item["check"] == "effect_boundaries"
    )
    ramp_segments = partition(ramp, ramp_seq, ramp_window, tmp_path)
    assert len(ramp_segments) == 1 and ramp_segments[0].native is False
    assert segment_safety(
        ramp,
        ramp_seq,
        ramp_segments[0],
        ramp_window,
        tmp_path,
        settings=settings,
    )["safe"] is True

    intro = Sequence(
        id="intro",
        width=64,
        height=48,
        fps=24,
        tracks=[
            Track(
                id="V",
                kind="video",
                clips=[
                    Clip(id="iv", asset="red", span=FrameRange(start=0, end=24))
                ],
            )
        ],
    )
    nested_main = Sequence(
        id="main",
        width=64,
        height=48,
        fps=24,
        tracks=[
            Track(
                id="V1",
                kind="video",
                clips=[
                    Clip(
                        id="child",
                        asset="intro",
                        nested=True,
                        span=FrameRange(start=0, end=24),
                    )
                ],
            )
        ],
    )
    nested = Project(
        assets=reuse_cut.assets, sequences=[intro, nested_main]
    )
    nested_seq = nested.sequence("main")
    nested_crossing = segment_safety(
        nested,
        nested_seq,
        FrameRange(start=0, end=12),
        FrameRange(start=0, end=24),
        tmp_path,
        settings=settings,
    )
    assert "effect_boundaries" in nested_crossing["blocking_checks"]
    assert "nested sequence clip" in next(
        item["reason"]
        for item in nested_crossing["reasons"]
        if item["check"] == "effect_boundaries"
    )
    nested_segments = partition(
        nested, nested_seq, FrameRange(start=0, end=24), tmp_path
    )
    assert len(nested_segments) == 1
    assert nested_segments[0].native is False
    assert segment_safety(
        nested,
        nested_seq,
        nested_segments[0],
        FrameRange(start=0, end=24),
        tmp_path,
        settings=settings,
    )["safe"] is True


def test_segment_cache_atomicity_integrity_and_gc(reuse_cut, tmp_path):
    cache = SegmentCache(tmp_path)
    source = tmp_path / "segment.bin"
    source.write_bytes(b"finished-segment-bytes")
    key = "c" * 64
    stored = cache.store(
        key,
        source,
        {
            "kind": "test",
            "extension": ".bin",
            "span": {"start": 0, "end": 1},
        },
    )
    assert stored["stored"] is True
    assert stored["sha256"] == hashlib.sha256(b"finished-segment-bytes").hexdigest()
    assert stored["bytes"] == len(b"finished-segment-bytes")
    assert cache.meta_path(key).is_file()
    assert not [p for p in cache.directory.iterdir() if p.name.startswith(".")]
    hit = cache.lookup(key)
    assert hit["cached"] is True and hit["reason"] == "hit"
    assert hit["path"] == stored["path"]
    assert hit["metadata"]["format"] == "openscissors.segment-cache/1"
    assert hit["metadata"]["file"] == f"{key}.bin"
    assert len(cache.entries()) == 1
    assert cache.inventory()["files"] == 2

    original_meta = cache.meta_path(key).read_text()
    cache.meta_path(key).write_text("{broken")
    assert cache.lookup(key)["reason"] == "corrupt_metadata"
    cache.meta_path(key).write_text(
        original_meta.replace(f'"{key}.bin"', '"../escape.bin"')
    )
    assert cache.lookup(key)["reason"] == "corrupt_metadata"
    cache.meta_path(key).write_text(original_meta)
    Path(stored["path"]).write_bytes(b"tampered")
    assert cache.lookup(key)["reason"] == "digest_mismatch"
    cache.store(key, source, {"kind": "test", "extension": ".bin"})
    Path(stored["path"]).unlink()
    assert cache.lookup(key)["reason"] == "missing_media"
    cache.store(key, source, {"kind": "test", "extension": ".bin"})
    tampered = original_meta.replace(
        '"engine_version": "openscissors-preview/2"',
        '"engine_version": "old-engine"',
    )
    cache.meta_path(key).write_text(tampered)
    stale = cache.lookup(key)
    assert stale["cached"] is False and stale["reason"] == "engine_version_changed"
    assert cache.lookup(key, verify_engine=False)["cached"] is True
    cache.store(key, source, {"kind": "test", "extension": ".bin"})

    other = tmp_path / "other.bin"
    other.write_bytes(b"other-segment")
    key_two = "d" * 64
    cache.store(key_two, other, {"kind": "test", "extension": ".bin"})
    pruned = cache.prune(valid_keys={key})
    assert key in pruned["kept_keys"]
    assert any(name == f"{key_two}.json" for name in pruned["removed_files"])
    assert not cache.meta_path(key_two).exists()
    with active_job(tmp_path, "segment-test"):
        with pytest.raises(ValueError, match="Active jobs"):
            cache.prune(valid_keys={key})
        dry = cache.prune(valid_keys=set(), dry_run=True)
        assert dry["dry_run"] is True and dry["removed_count"] >= 2
    invalidated = cache.invalidate(key)
    assert invalidated["removed"]
    assert cache.entries() == []

    cache.store(key, source, {"kind": "test", "extension": ".bin"})
    report = inventory(reuse_cut, tmp_path)
    assert report["cache"]["segments"]["files"] >= 2
    store = Store(tmp_path / "project.osc.json")
    store.create(reuse_cut)
    with active_job(tmp_path, "render"):
        with pytest.raises(ValueError, match="Active jobs"):
            gc(store)
    collected = gc(store)
    assert collected["cache"]["segments"]["deleted_files"] >= 2
    assert not cache.entries()


def test_reuse_plan_explains_reuse_safety_and_missing_assets(
    reuse_cut, tmp_path
):
    seq = reuse_cut.sequence("main")
    encoded = encoded_segment_settings(seq, gop=24)
    cold = reuse_plan(
        reuse_cut, reuse_cut, tmp_path, settings=encoded
    )
    assert cold["summary"]["segments"] == 3
    assert cold["summary"]["reusable"] == 0
    assert cold["summary"]["full_render_required"] is True
    assert cold["summary"]["decision"] == "full_render"
    assert all(entry["decision"] == "render" for entry in cold["segments"])
    assert all(
        any(reason["code"] == "cache_miss" for reason in entry["reasons"])
        for entry in cold["segments"]
    )
    assert any(
        reason["code"] == "no_reusable_segments"
        for reason in cold["summary"]["reasons"]
    )

    warm = render_delivery_reuse(
        reuse_cut, "main", tmp_path / "warm.mp4", root=tmp_path, gop=24
    )
    assert warm["summary"]["encoded"] == 3
    revised = title_revision(reuse_cut)
    plan = reuse_plan(
        reuse_cut, revised, tmp_path, settings=encoded
    )
    decisions = [entry["decision"] for entry in plan["segments"]]
    assert decisions == ["render", "reuse", "render"]
    assert plan["summary"]["reusable"] == 1
    assert plan["summary"]["render"] == 2
    assert plan["summary"]["decision"] == "partial"
    assert plan["summary"]["full_render_required"] is False
    changed = plan["segments"][0]
    assert changed["changed_kinds"] == ["rasterized_layers"]
    assert changed["reasons"][0]["code"] == "content_changed"
    assert changed["cached"] is False
    reused = plan["segments"][1]
    assert reused["cached"] is True
    assert reused["reasons"][0]["code"] == "reuse"
    assert "reused" in reused["explanation"]

    gained = apply(reuse_cut, Mixdown(sequence="main", settings=Mix(gain_db=-3)))
    gain_plan = reuse_plan(
        reuse_cut, gained, tmp_path, settings=encoded
    )
    assert [entry["decision"] for entry in gain_plan["segments"]] == [
        "reuse",
        "reuse",
        "reuse",
    ]
    assert gain_plan["summary"]["decision"] == "reuse"
    assert gain_plan["summary"]["changed_kinds"] == []
    assert all(entry["keys_match"] for entry in gain_plan["segments"])

    unsafe = reuse_plan(
        reuse_cut,
        reuse_cut,
        tmp_path,
        window=FrameRange(start=12, end=84),
        settings=encoded,
    )
    assert unsafe["summary"]["full_render_required"] is True
    assert unsafe["summary"]["unsafe"] == len(unsafe["segments"])
    assert all(entry["decision"] == "unsafe" for entry in unsafe["segments"])
    assert any(
        reason["code"] == "unsafe_boundary"
        and reason["check"] == "keyframes"
        for reason in unsafe["summary"]["reasons"]
    )
    assert "failed safety checks" in unsafe["summary"]["explanation"]

    red = reuse_cut.asset("red")
    missing = apply(
        reuse_cut,
        UpdateAsset(
            asset=Asset(
                id="red",
                path="missing.mkv",
                duration=red.duration,
                streams=red.streams,
            )
        ),
    )
    missing_plan = reuse_plan(
        reuse_cut, missing, tmp_path, settings=encoded
    )
    assert missing_plan["missing_assets"]
    assert missing_plan["summary"]["full_render_required"] is True
    assert any(
        reason["code"] == "missing_asset"
        for reason in missing_plan["summary"]["reasons"]
    )
    assert any(
        entry["missing_assets"] for entry in missing_plan["segments"]
    )

    key_one = segment_key(
        reuse_cut,
        seq,
        FrameRange(start=24, end=72),
        tmp_path,
        native=True,
        settings=encoded,
    )
    key_again = segment_key(
        reuse_cut,
        seq,
        FrameRange(start=24, end=72),
        tmp_path,
        native=True,
        settings=encoded,
    )
    assert key_one == key_again
    changed_key = segment_key(
        revised,
        revised.sequence("main"),
        FrameRange(start=0, end=24),
        tmp_path,
        native=False,
        settings=encoded,
    )
    base_key = segment_key(
        reuse_cut,
        seq,
        FrameRange(start=0, end=24),
        tmp_path,
        native=False,
        settings=encoded,
    )
    assert changed_key != base_key


def test_lossless_segment_reuse_cancel_and_resume(reuse_cut, tmp_path):
    reference = tmp_path / "reference.mp4"
    render(reuse_cut, "main", reference, root=tmp_path, preview=False)
    first = tmp_path / "first.mp4"
    r1 = render_with_reuse(reuse_cut, "main", first, root=tmp_path)
    assert r1["mode"] == "reuse"
    assert r1["reuse"]["hits"] == 0
    assert r1["reuse"]["misses"] == 3
    assert r1["reuse"]["stored"] == 3
    assert r1["stats"]["segment_cache"]["rendered_frames"] == 96
    decisions = r1["stats"]["segment_cache"]["decisions"]
    assert [entry["decision"] for entry in decisions] == [
        "render",
        "render",
        "render",
    ]
    assert all(entry["stored"] for entry in decisions)

    second = tmp_path / "second.mp4"
    r2 = render_with_reuse(reuse_cut, "main", second, root=tmp_path)
    assert r2["reuse"]["hits"] == 3 and r2["reuse"]["misses"] == 0
    assert r2["reuse"]["stored"] == 0
    assert r2["stats"]["segment_cache"]["reused_frames"] == 96
    assert all(
        entry["decision"] == "reuse"
        for entry in r2["stats"]["segment_cache"]["decisions"]
    )
    frames_ref = raw_frames(reference)
    frames_first = raw_frames(first)
    frames_second = raw_frames(second)
    assert frames_first.shape == frames_ref.shape
    assert mean_diff(frames_first, frames_ref) < 2
    assert mean_diff(frames_second, frames_first) == 0

    revised = title_revision(reuse_cut)
    third_reference = tmp_path / "third-reference.mp4"
    render(revised, "main", third_reference, root=tmp_path, preview=False)
    third = tmp_path / "third.mp4"
    r3 = render_with_reuse(revised, "main", third, root=tmp_path)
    assert r3["reuse"]["hits"] == 1
    assert r3["reuse"]["misses"] == 2
    assert r3["reuse"]["stored"] == 2
    decisions = r3["stats"]["segment_cache"]["decisions"]
    assert [entry["decision"] for entry in decisions] == [
        "render",
        "reuse",
        "render",
    ]
    frames_third = raw_frames(third)
    assert mean_diff(frames_third, raw_frames(third_reference)) < 2
    assert mean_diff(frames_third, frames_first) > 0

    cancel_root = tmp_path / "cancel-root"
    cancel_root.mkdir()
    cancelling = title_revision(reuse_cut, text="CancelRun")
    cancelled = threading.Event()
    cancel_out = tmp_path / "cancel.mp4"

    def cancel_progress(info):
        if (
            info.get("phase") == "encoding"
            and info.get("rendered", 0) >= 24
            and not cancelled.is_set()
        ):
            cancelled.set()

    with pytest.raises(InterruptedError):
        render_with_reuse(
            cancelling,
            "main",
            cancel_out,
            root=cancel_root,
            cancelled=cancelled,
            progress=cancel_progress,
        )
    assert not cancel_out.exists()
    entries = SegmentCache(cancel_root).entries()
    assert len(entries) == 1 and entries[0]["valid"] is True
    assert all(entry["valid"] for entry in entries)

    resumed_out = tmp_path / "resumed.mp4"
    resumed = render_with_reuse(
        cancelling, "main", resumed_out, root=cancel_root
    )
    assert resumed["reuse"]["hits"] == 1
    assert resumed["reuse"]["misses"] == 2
    cancel_reference = tmp_path / "cancel-reference.mp4"
    render(cancelling, "main", cancel_reference, root=cancel_root, preview=False)
    frames_resumed = raw_frames(resumed_out)
    assert mean_diff(frames_resumed, raw_frames(cancel_reference)) < 2
    audio_resumed = raw_audio(resumed_out)
    audio_reference = raw_audio(cancel_reference)
    assert len(audio_resumed) == len(audio_reference)
    assert mean_diff(audio_resumed, audio_reference) < 30


def test_delivery_reuse_correctness_captions_and_fallback(reuse_cut, tmp_path):
    reference = tmp_path / "reference.mp4"
    render(reuse_cut, "main", reference, root=tmp_path, preview=False)
    first = tmp_path / "first.mp4"
    r1 = render_delivery_reuse(reuse_cut, "main", first, root=tmp_path, gop=24)
    assert r1["mode"] == "delivery-reuse"
    assert r1["summary"]["segments"] == 3
    assert r1["summary"]["reused"] == 0
    assert r1["summary"]["encoded"] == 3
    assert r1["summary"]["full_render_required"] is False
    assert r1["settings"]["burn_captions"] is True
    assert r1["audio"]["samples"] == 192000
    assert r1["audio"]["decision"] == "encode"
    assert r1["audio"]["reused"] is False
    assert r1["cache"]["hits"] == 0 and r1["cache"]["misses"] == 3
    mix_cache = SegmentCache(tmp_path, "mixes")
    mix_entries = mix_cache.entries()
    assert len(mix_entries) == 1 and mix_entries[0]["valid"] is True
    assert inventory(reuse_cut, tmp_path)["cache"]["mixes"]["files"] >= 2
    assert [entry["decision"] for entry in r1["segments"]] == [
        "encoded",
        "encoded",
        "encoded",
    ]
    assert all(entry["safety"]["safe"] for entry in r1["segments"])
    assert all(entry["explanation"] for entry in r1["segments"])
    frames, rate = probe_video(first)
    assert frames == 96 and rate == Fraction(24)
    frames_ref = raw_frames(reference)
    frames_first = raw_frames(first)
    assert frames_first.shape == frames_ref.shape
    assert mean_diff(frames_first, frames_ref) < 8
    audio_ref = raw_audio(reference)
    audio_first = raw_audio(first)
    assert len(audio_first) == len(audio_ref)
    assert mean_diff(audio_first, audio_ref) < 100

    second = tmp_path / "second.mp4"
    r2 = render_delivery_reuse(reuse_cut, "main", second, root=tmp_path, gop=24)
    assert r2["summary"]["reused"] == 3
    assert r2["summary"]["encoded"] == 0
    assert r2["cache"] == {"hits": 3, "misses": 0, "stored": 0}
    assert r2["audio"]["decision"] == "reuse"
    assert r2["audio"]["reused"] is True
    assert all(
        entry["decision"] == "reuse" and entry["cached"]
        for entry in r2["segments"]
    )
    assert mean_diff(raw_frames(second), frames_first) == 0

    revised = title_revision(reuse_cut)
    revised_reference = tmp_path / "revised-reference.mp4"
    render(revised, "main", revised_reference, root=tmp_path, preview=False)
    third = tmp_path / "third.mp4"
    r3 = render_delivery_reuse(revised, "main", third, root=tmp_path, gop=24)
    assert r3["summary"]["reused"] == 1
    assert r3["summary"]["encoded"] == 2
    assert r3["summary"]["reused_frames"] == 48
    assert r3["summary"]["encoded_frames"] == 48
    assert r3["audio"]["decision"] == "reuse"
    assert r3["audio"]["reused"] is True
    assert r3["audio"]["cache_reason"] == "hit"
    assert [entry["decision"] for entry in r3["segments"]] == [
        "encoded",
        "reuse",
        "encoded",
    ]
    frames_third = raw_frames(third)
    assert mean_diff(frames_third, raw_frames(revised_reference)) < 8
    frame_size = 64 * 48 * 3
    assert not np.array_equal(
        frames_third[5 * frame_size : 6 * frame_size],
        frames_first[5 * frame_size : 6 * frame_size],
    )
    assert mean_diff(
        frames_third[48 * frame_size : 49 * frame_size],
        frames_first[48 * frame_size : 49 * frame_size],
    ) < 8

    gained = apply(reuse_cut, Mixdown(sequence="main", settings=Mix(gain_db=-3)))
    fourth = tmp_path / "fourth.mp4"
    r4 = render_delivery_reuse(gained, "main", fourth, root=tmp_path, gop=24)
    assert r4["summary"]["reused"] == 3
    assert r4["summary"]["encoded"] == 0
    assert r4["audio"]["decision"] == "encode"
    assert r4["audio"]["reused"] is False
    frames_fourth = raw_frames(fourth)
    assert mean_diff(frames_fourth, frames_first) == 0
    audio_gain = raw_audio(fourth)
    ratio = float(
        np.sqrt(np.mean(audio_gain.astype(np.float64) ** 2))
        / np.sqrt(np.mean(audio_first.astype(np.float64) ** 2))
    )
    assert 0.65 < ratio < 0.76

    unsafe_out = tmp_path / "unsafe.mp4"
    window = FrameRange(start=12, end=84)
    fallback = render_delivery_reuse(
        reuse_cut,
        "main",
        unsafe_out,
        root=tmp_path,
        window=window,
        gop=24,
    )
    assert fallback["mode"] == "full"
    assert fallback["summary"]["full_render_required"] is True
    assert "unsafe segment boundaries" in fallback["fallback"]
    assert any(
        reason["check"] == "keyframes"
        and "GOP" in reason["message"]
        for reason in fallback["summary"]["reasons"]
    )
    assert probe_video(unsafe_out)[0] == 72
    window_reference = tmp_path / "window-reference.mp4"
    render(reuse_cut, "main", window_reference, root=tmp_path, window=window)
    assert mean_diff(raw_frames(unsafe_out), raw_frames(window_reference)) < 8
    with pytest.raises(ValueError, match="Full render required"):
        render_delivery_reuse(
            reuse_cut,
            "main",
            tmp_path / "no-fallback.mp4",
            root=tmp_path,
            window=window,
            gop=24,
            allow_fallback=False,
        )

    cancel_root = tmp_path / "delivery-cancel"
    cancel_root.mkdir()
    cancelling = title_revision(reuse_cut, text="DeliveryCancel")
    cancelled = threading.Event()
    cancel_out = tmp_path / "delivery-cancel.mp4"

    def cancel_progress(info):
        if (
            info.get("phase") == "encoding"
            and info.get("rendered", 0) >= 24
            and not cancelled.is_set()
        ):
            cancelled.set()

    with pytest.raises(InterruptedError):
        render_delivery_reuse(
            cancelling,
            "main",
            cancel_out,
            root=cancel_root,
            gop=24,
            cancelled=cancelled,
            progress=cancel_progress,
        )
    assert not cancel_out.exists()
    entries = SegmentCache(cancel_root).entries()
    assert len(entries) == 1 and entries[0]["valid"] is True
    resumed_out = tmp_path / "delivery-resumed.mp4"
    resumed = render_delivery_reuse(
        cancelling, "main", resumed_out, root=cancel_root, gop=24
    )
    assert resumed["summary"]["reused"] == 1
    assert resumed["summary"]["encoded"] == 2
    cancel_reference = tmp_path / "delivery-cancel-reference.mp4"
    render(
        cancelling, "main", cancel_reference, root=cancel_root, preview=False
    )
    assert mean_diff(raw_frames(resumed_out), raw_frames(cancel_reference)) < 8
    assert mean_diff(raw_audio(resumed_out), raw_audio(cancel_reference)) < 100


def test_fractional_fps_nested_transition_and_ramp_reference(tmp_path):
    project = Project(
        sequences=[
            Sequence(
                id="main",
                width=64,
                height=48,
                fps=Fraction(30000, 1001),
            )
        ]
    )
    for name, color, hz in [("red", "red", 440), ("blue", "blue", 880)]:
        asset = make_media(
            tmp_path,
            name,
            color,
            hz,
            fps="30000/1001",
            duration="4",
        )
        assert asset.info.fps == Fraction(30000, 1001)
        project = apply(project, Register(asset=asset))
    project = apply(
        project,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(
            track="V1",
            clip={"id": "a", "asset": "red", "span": {"start": 0, "end": 30}},
        ),
        Place(
            track="V1",
            clip={"id": "b", "asset": "blue", "span": {"start": 30, "end": 60}},
        ),
        Place(
            track="A1",
            clip={"id": "va", "asset": "red", "span": {"start": 0, "end": 30}},
        ),
        Place(
            track="A1",
            clip={"id": "vb", "asset": "blue", "span": {"start": 30, "end": 60}},
        ),
    )
    full = tmp_path / "fractional-full.mp4"
    render(project, "main", full, root=tmp_path)
    inc = tmp_path / "fractional-inc.mp4"
    first = render_delivery_reuse(
        project, "main", inc, root=tmp_path, gop=15
    )
    assert first["summary"]["segments"] == 2
    assert first["summary"]["encoded"] == 2
    assert first["summary"]["full_render_required"] is False
    frames, rate = probe_video(inc)
    assert frames == 60
    assert rate == Fraction(30000, 1001)
    assert mean_diff(raw_frames(inc), raw_frames(full)) < 8
    assert raw_frames(inc).shape == raw_frames(full).shape
    warm = render_delivery_reuse(
        project,
        "main",
        tmp_path / "fractional-warm.mp4",
        root=tmp_path,
        gop=15,
    )
    assert warm["summary"]["reused"] == 2
    assert warm["summary"]["encoded"] == 0

    intro = Sequence(
        id="intro",
        width=64,
        height=48,
        fps=24,
        tracks=[
            Track(
                id="V",
                kind="video",
                clips=[
                    Clip(id="iv", asset="red", span=FrameRange(start=0, end=24))
                ],
            ),
            Track(
                id="A",
                kind="audio",
                clips=[
                    Clip(id="ia", asset="red", span=FrameRange(start=0, end=24))
                ],
            ),
        ],
    )
    nested_main = Sequence(
        id="main",
        width=64,
        height=48,
        fps=24,
        tracks=[
            Track(
                id="V1",
                kind="video",
                clips=[
                    Clip(
                        id="child",
                        asset="intro",
                        nested=True,
                        span=FrameRange(start=0, end=24),
                    ),
                    Clip(
                        id="tail",
                        asset="blue",
                        span=FrameRange(start=24, end=48),
                    ),
                ],
            ),
            Track(
                id="A1",
                kind="audio",
                clips=[
                    Clip(
                        id="voice",
                        asset="blue",
                        span=FrameRange(start=0, end=48),
                    )
                ],
            ),
        ],
    )
    nested_assets = tuple(
        asset
        for asset in project.assets
        if asset.id in ("red", "blue")
    )
    nested = Project(assets=nested_assets, sequences=[intro, nested_main])
    nested_root = tmp_path / "nested"
    nested_root.mkdir()
    nested_full = nested_root / "full.mp4"
    render(nested, "main", nested_full, root=nested_root)
    nested_inc = nested_root / "inc.mp4"
    nested_first = render_delivery_reuse(
        nested, "main", nested_inc, root=nested_root, gop=24
    )
    assert [entry["decision"] for entry in nested_first["segments"]] == [
        "encoded",
        "encoded",
    ]
    assert mean_diff(raw_frames(nested_inc), raw_frames(nested_full)) < 8
    edited = apply(
        nested,
        Visual(
            sequence="intro",
            track="V",
            clip_id="iv",
            settings=Picture(grade=Grade(exposure=0.5)),
        ),
    )
    edited_full = nested_root / "edited-full.mp4"
    render(edited, "main", edited_full, root=nested_root)
    edited_inc = nested_root / "edited-inc.mp4"
    nested_second = render_delivery_reuse(
        edited, "main", edited_inc, root=nested_root, gop=24
    )
    assert [entry["decision"] for entry in nested_second["segments"]] == [
        "encoded",
        "reuse",
    ]
    assert nested_second["summary"]["reused"] == 1
    assert nested_second["summary"]["encoded"] == 1
    assert mean_diff(raw_frames(edited_inc), raw_frames(edited_full)) < 8
    assert mean_diff(raw_frames(edited_inc), raw_frames(nested_inc)) > 0

    crossed = apply(
        nested,  # placeholder to avoid reusing name
        Mixdown(sequence="main", settings=Mix(gain_db=0)),
    )
    assert crossed.sequence("main").id == "main"

    base_cut = Project(
        assets=tuple(
            asset for asset in project.assets if asset.id in ("red", "blue")
        ),
        sequences=[
            Sequence(
                id="main",
                width=64,
                height=48,
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="base",
                                asset="red",
                                span=FrameRange(start=0, end=24),
                            ),
                            Clip(
                                id="next",
                                asset="blue",
                                span=FrameRange(start=24, end=48),
                                source_in=Fraction(1, 2),
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    transition_project = apply(
        base_cut,
        Crossfade(
            track="V1",
            clip_id="next",
            value=Transition(frames=8),
        ),
    )
    transition_full = tmp_path / "transition-full.mp4"
    render(transition_project, "main", transition_full, root=tmp_path)
    transition_inc = tmp_path / "transition-inc.mp4"
    transition_first = render_delivery_reuse(
        transition_project, "main", transition_inc, root=tmp_path, gop=4
    )
    assert transition_first["mode"] == "full"
    assert transition_first["summary"]["full_render_required"] is True
    assert "unsafe segment boundaries" in transition_first["fallback"]
    assert any(
        reason["check"] == "effect_boundaries"
        and "transition window" in reason["message"]
        for reason in transition_first["summary"]["reasons"]
    )
    assert mean_diff(raw_frames(transition_inc), raw_frames(transition_full)) < 8
    transition_again = render_delivery_reuse(
        transition_project,
        "main",
        tmp_path / "transition-again.mp4",
        root=tmp_path,
        gop=4,
    )
    assert transition_again["mode"] == "full"
    assert mean_diff(
        raw_frames(tmp_path / "transition-again.mp4"),
        raw_frames(transition_full),
    ) < 8

    ramp_project = Project(
        assets=tuple(
            asset for asset in project.assets if asset.id in ("red", "blue")
        ),
        sequences=[
            Sequence(
                id="main",
                width=64,
                height=48,
                fps=24,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="ramp",
                                asset="blue",
                                span=FrameRange(start=0, end=48),
                                rate=Fraction(1, 2),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    ramp_full = tmp_path / "ramp-full.mp4"
    render(ramp_project, "main", ramp_full, root=tmp_path)
    ramp_inc = tmp_path / "ramp-inc.mp4"
    ramp_first = render_delivery_reuse(
        ramp_project, "main", ramp_inc, root=tmp_path, gop=24
    )
    assert ramp_first["summary"]["full_render_required"] is False
    assert ramp_first["segments"][0]["native"] is False
    assert mean_diff(raw_frames(ramp_inc), raw_frames(ramp_full)) < 8
    ramp_warm = render_delivery_reuse(
        ramp_project,
        "main",
        tmp_path / "ramp-warm.mp4",
        root=tmp_path,
        gop=24,
    )
    assert ramp_warm["summary"]["reused"] == 1
    assert ramp_warm["summary"]["encoded"] == 0


def test_audio_mix_and_segment_content_change_with_restored_mtime(tmp_path):
    video_path = tmp_path / "video.mkv"
    blue_video = tmp_path / "video-blue.mkv"
    for path, color in ((video_path, "red"), (blue_video, "blue")):
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=64x48:r=24:d=1",
            "-c:v",
            "ffv1",
            path,
        )
    assert video_path.stat().st_size == blue_video.stat().st_size
    wav_a = tmp_path / "score-a.wav"
    wav_b = tmp_path / "score-b.wav"
    for path, hz in ((wav_a, 440), (wav_b, 880)):
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate=48000:duration=1",
            "-c:a",
            "pcm_s16le",
            path,
        )
    assert wav_a.stat().st_size == wav_b.stat().st_size
    project = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    project = apply(
        project,
        Register(asset=probe("video", video_path)),
        Register(asset=probe("score", wav_a)),
        AddTrack(track="V1", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(
            track="V1",
            clip={"id": "picture", "asset": "video", "span": {"start": 0, "end": 24}},
        ),
        Place(
            track="A1",
            clip={"id": "music", "asset": "score", "span": {"start": 0, "end": 24}},
        ),
    )
    first = tmp_path / "first.mp4"
    r1 = render_delivery_reuse(project, "main", first, root=tmp_path, gop=24)
    assert r1["mode"] == "delivery-reuse"
    assert r1["summary"]["full_render_required"] is False
    assert r1["audio"]["decision"] == "encode"
    assert r1["audio"]["reused"] is False

    seq = project.sequence("main")
    window = FrameRange(start=0, end=24)
    audio_before = audio_dependencies(project, "main", tmp_path, window=window)
    _replace_restoring_stat(wav_a, wav_b.read_bytes())
    audio_after = audio_dependencies(project, "main", tmp_path, window=window)
    assert audio_after["digest"] != audio_before["digest"]
    second = tmp_path / "second.mp4"
    r2 = render_delivery_reuse(project, "main", second, root=tmp_path, gop=24)
    assert r2["audio"]["decision"] == "encode"
    assert r2["audio"]["reused"] is False
    assert r2["audio"]["key"] != r1["audio"]["key"]
    assert r2["summary"]["reused"] == r1["summary"]["segments"]
    assert r2["summary"]["encoded"] == 0
    audio_first = raw_audio(first)
    audio_second = raw_audio(second)
    assert audio_first.shape == audio_second.shape
    assert mean_diff(audio_second, audio_first) > 100

    _replace_restoring_stat(video_path, blue_video.read_bytes())
    plans = reuse_plan(
        project,
        project,
        tmp_path,
        settings=encoded_segment_settings(seq, gop=24),
    )
    assert plans["segments"][0]["decision"] == "render"
    assert not plans["segments"][0]["cached"]
    third = tmp_path / "third.mp4"
    r3 = render_delivery_reuse(project, "main", third, root=tmp_path, gop=24)
    assert r3["summary"]["reused"] == 0
    assert r3["summary"]["encoded"] == r3["summary"]["segments"]
    assert all(entry["decision"] == "encoded" for entry in r3["segments"])
    assert r3["audio"]["decision"] == "reuse"
    assert r3["audio"]["reused"] is True
    assert mean_diff(raw_frames(third), raw_frames(first)) > 20
