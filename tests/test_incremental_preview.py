import json
import os
import shutil
import subprocess
import threading
import time
from fractions import Fraction

import pytest
from PIL import Image

from openscissors import FrameRange, Project, Sequence
from openscissors.cache import active_job, inventory
from openscissors.captions import Cue
from openscissors.cost import change_report
from openscissors.edit import (
    AddTrack,
    Captions,
    Mixdown,
    Place,
    Register,
    Slip,
    UpdateAsset,
    Visual,
    apply,
)
from openscissors.effects import Card, CardText, Grade, Picture
from openscissors.media import probe, render
from openscissors.model import Asset, MediaInfo
from openscissors.preview import (
    ENGINE_VERSION,
    FACTORS,
    PRIMARY_KINDS,
    FrameCache,
    PreviewService,
    audio_dependencies,
    compare_dependencies,
    region_dependencies,
    render_with_reuse,
    sequence_dependencies,
    subtitle_dependencies,
    video_dependencies,
)
from openscissors.sound import Mix
from openscissors.video import region_spec

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)


def ffmpeg(*args):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)]
    )


def _asset_with(asset, **changes):
    return Asset.model_validate({**asset.model_dump(mode="json"), **changes})


def _replace_restoring_stat(path, data):
    stat = path.stat()
    assert len(data) == stat.st_size
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    current = path.stat()
    assert current.st_size == stat.st_size
    assert current.st_mtime_ns == stat.st_mtime_ns


@pytest.fixture
def cut(tmp_path):
    p = Project(sequences=[Sequence(id="main", width=64, height=48, fps=24)])
    for name, color, hz in [("red", "red", 440), ("blue", "blue", 880)]:
        path = tmp_path / f"{name}.mkv"
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=64x48:r=24:d=4",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={hz}:sample_rate=48000:duration=4",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            path,
        )
        p = apply(p, Register(asset=probe(name, path)))
    title = Asset(
        id="title",
        kind="card",
        card=Card(lines=(CardText(text="Hello"),)),
    )
    p = apply(p, Register(asset=title))
    return apply(
        p,
        AddTrack(track="V1", kind="video"),
        AddTrack(track="V2", kind="video"),
        AddTrack(track="A1", kind="audio"),
        Place(
            track="V1",
            clip={"id": "base", "asset": "red", "span": {"start": 0, "end": 48}},
        ),
        Place(
            track="V1",
            clip={
                "id": "tail",
                "asset": "blue",
                "span": {"start": 48, "end": 96},
                "source_in": "1",
            },
        ),
        Place(
            track="V2",
            clip={"id": "title", "asset": "title", "span": {"start": 0, "end": 24}},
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


def _title_revision(cut, text="Hallo"):
    return apply(
        cut,
        UpdateAsset(
            asset=Asset(
                id="title",
                kind="card",
                card=Card(lines=(CardText(text=text),)),
            )
        ),
    )


def test_dependency_accounting_classifies_kinds_and_factors(cut, tmp_path):
    seq = cut.sequence("main")
    region = FrameRange(start=0, end=24)
    _, _, spec_digest = region_spec(cut, seq, region, tmp_path, preview=True)
    deps = region_dependencies(cut, seq, region, tmp_path, preview=True)
    assert deps["digest"] == spec_digest
    assert deps["engine_version"] == ENGINE_VERSION
    assert set(deps["kinds"]) == set(PRIMARY_KINDS)
    assert set(deps["factors"]) == set(FACTORS)
    assert deps["factors"]["engine_version"] == ENGINE_VERSION
    source_ids = {item["id"] for item in deps["kinds"]["source_reads"]["items"]}
    raster_ids = {
        item["id"] for item in deps["kinds"]["rasterized_layers"]["items"]
    }
    assert "video-asset:red" in source_ids
    assert raster_ids == {"raster:title"}
    assert deps["kinds"]["mix_buses"]["applies"] is False

    full = sequence_dependencies(cut, "main", tmp_path)
    assert any(
        item["id"] == "mix:master" for item in full["kinds"]["mix_buses"]["items"]
    )
    assert any(
        item["id"] == "subtitle-style:Default"
        for item in full["kinds"]["subtitles"]["items"]
    )
    assert full["kinds"]["encoded_segments"]["applies"] is True
    assert len(full["kinds"]["encoded_segments"]["items"]) >= 2

    captioned = apply(
        cut,
        Captions(
            sequence="main",
            cues=(Cue(span={"start": 18, "end": 30}, text="Hello"),),
        ),
    )
    window = FrameRange(start=0, end=96)
    subs_before = subtitle_dependencies(cut, "main", tmp_path, window=window)
    subs_after = subtitle_dependencies(captioned, "main", tmp_path, window=window)
    subs_diff = compare_dependencies(subs_before, subs_after)
    assert subs_diff["changed_kinds"] == ["subtitles"]
    assert subs_diff["changed_factors"] == ["content", "time_mappings"]
    assert any(
        "cue" in item for item in subs_diff["changes"]["subtitles"]["added"]
    )
    video_before = video_dependencies(cut, "main", tmp_path, window=window)
    video_after = video_dependencies(captioned, "main", tmp_path, window=window)
    assert video_before["digest"] == video_after["digest"]
    audio_before = audio_dependencies(cut, "main", tmp_path, window=window)
    audio_after = audio_dependencies(captioned, "main", tmp_path, window=window)
    assert audio_before["digest"] == audio_after["digest"]

    titled = _title_revision(cut)
    title_diff = compare_dependencies(
        video_dependencies(cut, "main", tmp_path, window=window),
        video_dependencies(titled, "main", tmp_path, window=window),
    )
    assert title_diff["changed_kinds"] == ["rasterized_layers"]
    assert title_diff["changed_factors"] == ["content"]
    assert title_diff["changes"]["rasterized_layers"]["modified"] == [
        "raster:title"
    ]
    assert (
        audio_dependencies(cut, "main", tmp_path, window=window)["digest"]
        == audio_dependencies(titled, "main", tmp_path, window=window)["digest"]
    )

    gained = apply(cut, Mixdown(sequence="main", settings=Mix(gain_db=-3)))
    gain_diff = compare_dependencies(
        audio_dependencies(cut, "main", tmp_path, window=window),
        audio_dependencies(gained, "main", tmp_path, window=window),
    )
    assert gain_diff["changed_kinds"] == ["mix_buses"]
    assert gain_diff["changed_factors"] == []
    assert gain_diff["changes"]["mix_buses"]["modified"] == ["mix:master"]

    graded = apply(
        cut,
        Visual(
            track="V1",
            clip_id="base",
            settings=Picture(grade=Grade(exposure=0.5)),
        ),
    )
    grade_diff = compare_dependencies(
        video_dependencies(cut, "main", tmp_path, window=window),
        video_dependencies(graded, "main", tmp_path, window=window),
    )
    assert grade_diff["changed_kinds"] == []
    assert grade_diff["changed_factors"] == ["render_settings"]
    assert (
        region_dependencies(cut, seq, region, tmp_path)["digest"]
        != region_dependencies(
            graded, graded.sequence("main"), region, tmp_path
        )["digest"]
    )

    slipped = apply(
        cut,
        Slip(track="V1", clip_id="tail", seconds=Fraction(1, 24)),
    )
    slip_diff = compare_dependencies(
        video_dependencies(cut, "main", tmp_path, window=window),
        video_dependencies(slipped, "main", tmp_path, window=window),
    )
    assert slip_diff["changed_kinds"] == []
    assert slip_diff["changed_factors"] == ["time_mappings"]


def test_frame_cache_metadata_proxy_seek_and_gc(cut, tmp_path):
    cache = FrameCache(tmp_path)
    stats = {}
    cold = cache.seek_frame(cut, "main", 10, root=tmp_path, stats=stats)
    assert cold["cached"] is False and cold["rendered"] is True
    assert cold["region"] == {"start": 0, "end": 48, "frames": 48}
    assert cold["width"] == 64 and cold["height"] == 48
    assert len(cold["rgb"]) == 64 * 48 * 3
    assert cold["explanation"]["code"] == "cold_render"
    assert stats == {"hits": 0, "misses": 1}
    assert cache.meta_path(cold["digest"]).is_file()
    assert cache.path(cold["digest"]).is_file()
    assert not list(cache.directory.glob("*.tmp"))

    warm_stats = {}
    warm = cache.seek_frame(cut, "main", 10, root=tmp_path, stats=warm_stats)
    assert warm["cached"] is True and warm["rendered"] is False
    assert warm["rgb"] == cold["rgb"]
    assert warm["explanation"]["code"] == "cache_hit"
    assert warm_stats == {"hits": 1, "misses": 0}

    legacy_digest = "a" * 64
    cache.path(legacy_digest).write_bytes(b"legacy")
    legacy = cache.lookup(legacy_digest)
    assert legacy["cached"] is True and legacy["reason"] == "legacy_hit"

    deps = region_dependencies(
        cut, cut.sequence("main"), FrameRange(start=0, end=24), tmp_path
    )
    metadata_digest = "b" * 64
    cache.write_meta(metadata_digest, deps)
    assert cache.lookup(metadata_digest)["cached"] is False
    cache.path(metadata_digest).write_bytes(b"frames")
    hit = cache.lookup(metadata_digest)
    assert hit["cached"] is True and hit["reason"] == "hit"
    meta_path = cache.meta_path(metadata_digest)
    meta = json.loads(meta_path.read_text())
    assert meta["format"] == "openscissors.frame-cache/1"
    assert meta["engine_version"] == ENGINE_VERSION
    meta["engine_version"] = "old-engine"
    meta_path.write_text(json.dumps(meta))
    stale = cache.lookup(metadata_digest)
    assert stale["cached"] is False
    assert stale["reason"] == "engine_version_changed"
    assert cache.lookup(metadata_digest, verify_engine=False)["cached"] is True
    meta_path.write_text("{broken")
    assert cache.lookup(metadata_digest)["reason"] == "corrupt_metadata"
    cache.invalidate(metadata_digest)
    assert not cache.path(metadata_digest).exists()
    assert not cache.meta_path(metadata_digest).exists()

    entries = cache.entries()
    assert any(entry["digest"] == cold["digest"] for entry in entries)
    pruned = cache.prune(valid_digests={cold["digest"]})
    assert pruned["kept_files"] >= 2
    assert any(item["digest"] == legacy_digest for item in pruned["removed"])
    with active_job(tmp_path, "preview-test"):
        with pytest.raises(ValueError, match="Active jobs"):
            cache.prune(valid_digests={cold["digest"]})
        dry = cache.prune(valid_digests={cold["digest"]}, dry_run=True)
        assert dry["dry_run"] is True
    report = inventory(cut, tmp_path)
    assert "segments" in report["cache"]
    assert report["cache"]["frames"]["files"] >= 1

    proxy_dir = tmp_path / ".osc" / "proxies"
    proxy_dir.mkdir(parents=True)
    shutil.copyfile(tmp_path / "red.mkv", proxy_dir / "red-proxy.mkv")
    red = cut.asset("red")
    proxied = apply(
        cut,
        UpdateAsset(
            asset=_asset_with(red, proxy=".osc/proxies/red-proxy.mkv")
        ),
    )
    region = FrameRange(start=0, end=24)
    _, _, proxy_spec_digest = region_spec(
        proxied, proxied.sequence("main"), region, tmp_path, preview=True
    )
    proxy_deps = region_dependencies(
        proxied, proxied.sequence("main"), region, tmp_path, preview=True
    )
    assert proxy_deps["digest"] == proxy_spec_digest
    red_item = next(
        item
        for item in proxy_deps["kinds"]["source_reads"]["items"]
        if item["id"] == "video-asset:red"
    )
    assert red_item["proxy"] is True
    assert red_item["resolved"].endswith("red-proxy.mkv")
    proxy_seek = FrameCache(tmp_path).seek_frame(
        proxied, "main", 10, root=tmp_path
    )
    assert proxy_seek["width"] == 64 and len(proxy_seek["rgb"]) == 64 * 48 * 3


def test_preview_service_cancels_obsolete_and_reports_staleness(cut, tmp_path):
    modes = {"mode": "block"}
    started = threading.Event()

    def renderer(
        project,
        sequence,
        output,
        *,
        root,
        window,
        preview,
        segmented,
        cancelled,
        progress,
        stats,
    ):
        if modes["mode"] == "block":
            started.set()
            while not cancelled.is_set():
                time.sleep(0.005)
            raise InterruptedError("Render cancelled")
        if cancelled.is_set():
            raise InterruptedError("Render cancelled")
        progress({"phase": "rendering", "rendered": 1, "total": 1})
        output.write_bytes(b"preview:" + str(project.assets[0].id).encode())
        stats["written"] = True

    service = PreviewService(tmp_path, renderer=renderer)
    first_out = tmp_path / "first.mp4"
    first = service.submit(cut, "main", output=first_out, overwrite=True)
    assert started.wait(2)
    revised = _title_revision(cut)
    modes["mode"] = "fast"
    second_out = tmp_path / "second.mp4"
    second = service.submit(revised, "main", output=second_out, overwrite=True)
    assert second["request_id"] != first["request_id"]
    done = service.wait(second["request_id"], timeout=5)
    assert done["state"] == "done" and done["current"] is True
    assert done["progress"] == {
        "phase": "rendering",
        "rendered": 1,
        "total": 1,
    }
    assert done["stats"] == {"written": True}
    assert second_out.read_bytes() == b"preview:red"
    obsolete = service.wait(first["request_id"], timeout=5)
    assert obsolete["state"] == "cancelled"
    assert obsolete["cancelled"] is True and obsolete["stale"] is True
    assert obsolete["current"] is False
    assert obsolete["superseded_by"] == second["request_id"]
    assert not first_out.exists()
    assert not list(tmp_path.glob(".*.part*"))
    current = service.current(revised)
    assert current["stale"] is False
    assert current["current"]["request_id"] == second["request_id"]
    events = service.events()
    assert any(
        event["event"] == "cancel_requested"
        and event["request_id"] == first["request_id"]
        for event in events
    )
    assert any(
        event["event"] == "done" and event["request_id"] == second["request_id"]
        for event in events
    )

    further = _title_revision(cut, text="Again")
    stale = service.current(further)
    assert stale["current"] is None and stale["stale"] is True
    assert stale["stale_reason"] == "project content changed"
    assert stale["last"]["request_id"] == second["request_id"]
    assert stale["last"]["stale"] is True
    assert second_out.exists()

    dedupe_service = PreviewService(tmp_path, renderer=renderer)
    source_out = tmp_path / "source.mp4"
    first_req = dedupe_service.submit(cut, "main", output=source_out, overwrite=True)
    first_done = dedupe_service.wait(first_req["request_id"], timeout=5)
    assert first_done["state"] == "done"
    copy_out = tmp_path / "copy.mp4"
    copied = dedupe_service.submit(cut, "main", output=copy_out, overwrite=True)
    assert copied["reused"] is True
    assert copied["source_request"] == first_req["request_id"]
    assert copied["request_id"] != first_req["request_id"]
    assert copied["current"] is True
    assert copied["revision"] == cut.revision
    assert copy_out.read_bytes() == source_out.read_bytes()
    copied_current = dedupe_service.current(cut)
    assert copied_current["stale"] is False
    assert copied_current["current"]["request_id"] == copied["request_id"]
    assert copied_current["current"]["output"] == str(copy_out.resolve())
    assert copied_current["current"]["published_path"] == str(copy_out.resolve())
    assert copied_current["current"]["revision"] == cut.revision
    copied_status = dedupe_service.status(copied["request_id"])
    assert copied_status["current"] is True
    assert copied_status["state"] == "done"
    assert copied_status["output"] == str(copy_out.resolve())
    assert any(
        event["event"] == "reused"
        and event["request_id"] == copied["request_id"]
        and event["source_request"] == first_req["request_id"]
        and event["output"] == str(copy_out.resolve())
        for event in dedupe_service.events()
    )
    same_again = dedupe_service.submit(
        cut, "main", output=source_out, overwrite=False
    )
    assert same_again["reused"] is True
    noop = cut.model_copy(update={"revision": cut.revision + 9})
    noop_out = tmp_path / "noop.mp4"
    noop_req = dedupe_service.submit(noop, "main", output=noop_out, overwrite=True)
    assert noop_req["reused"] is True
    noop_current = dedupe_service.current(noop)
    assert noop_current["stale"] is False
    assert noop_current["revision_matches"] is True
    assert noop_current["latest_revision"] == noop.revision
    assert noop_current["current"]["request_id"] == noop_req["request_id"]
    assert noop_current["current"]["output"] == str(noop_out.resolve())
    assert noop_current["current"]["revision"] == noop.revision

    obsolete_service = PreviewService(tmp_path, renderer=renderer)
    modes["mode"] = "block"
    started.clear()
    pending = obsolete_service.submit(
        cut, "main", output=tmp_path / "pending.mp4", overwrite=True
    )
    assert started.wait(2)
    affected = obsolete_service.cancel_obsolete(revised)
    assert any(item["request_id"] == pending["request_id"] for item in affected)
    settled = obsolete_service.wait(pending["request_id"], timeout=5)
    assert settled["state"] == "cancelled"
    assert settled["stale"] is True
    assert obsolete_service.cancel_obsolete(revised) == []
    obsolete_service.close()
    dedupe_service.close()
    service.close()


def test_change_report_explains_reuse_decisions_and_misses(cut, tmp_path):
    render(cut, "main", tmp_path / "warm.mp4", root=tmp_path, preview=True)
    render_with_reuse(cut, "main", tmp_path / "warm-lossless.mp4", root=tmp_path)
    revised = _title_revision(cut)
    report = change_report(cut, revised, tmp_path)
    assert report["reuse"]["no_op"] is False
    assert report["reuse"]["picture"]["decision"] == "partial"
    assert report["reuse"]["picture"]["rendered_frames"] == 48
    assert report["reuse"]["picture"]["reused_frames"] == 48
    assert report["reuse"]["audio"]["decision"] == "reuse"
    assert report["reuse"]["subtitles"]["decision"] == "reuse"
    assert report["reuse"]["classes"]["rasterized_layers"] is True
    assert report["reuse"]["classes"]["mix_buses"] is False
    assert report["reuse"]["classes"]["subtitles"] is False
    assert report["reuse"]["classes"]["encoded_segments"] is True
    assert report["reuse"]["classes"]["render_settings"] is False
    assert report["reuse"]["classes"]["time_mappings"] is False
    assert report["video"]["cache"]["hit_regions"] == 1
    assert report["video"]["cache"]["miss_regions"] == 1
    changed_region, unchanged_region = report["regions"]
    assert changed_region["cached"] is False
    assert changed_region["explanation"]["code"] == "dependency_changed"
    assert changed_region["explanation"]["changed_kinds"] == [
        "rasterized_layers"
    ]
    assert unchanged_region["cached"] is True
    assert unchanged_region["explanation"]["code"] == "legacy_cache_hit"
    assert unchanged_region["explanation"]["changed_kinds"] == []
    assert any("rasterized_layers" in text for text in report["reuse"]["explanation"])
    assert report["dependencies"]["classes"]["rasterized_layers"] is True
    assert report["segments"]["summary"]["decision"] == "partial"
    changed_segment = report["segments"]["segments"][0]
    assert changed_segment["decision"] == "render"
    assert changed_segment["reasons"][0]["code"] == "content_changed"
    assert changed_segment["changed_kinds"] == ["rasterized_layers"]

    gained = apply(cut, Mixdown(sequence="main", settings=Mix(gain_db=-3)))
    gain_report = change_report(cut, gained, tmp_path)
    assert gain_report["reuse"]["picture"]["decision"] == "reuse"
    assert gain_report["reuse"]["audio"]["decision"] == "reencode"
    assert gain_report["reuse"]["subtitles"]["decision"] == "reuse"
    assert gain_report["reuse"]["classes"]["mix_buses"] is True
    assert gain_report["reuse"]["classes"]["rasterized_layers"] is False
    assert gain_report["reuse"]["classes"]["encoded_segments"] is False
    assert gain_report["delivery"]["visual_changed_frames"] == 0
    assert gain_report["delivery"]["requires_encode"] is True
    assert gain_report["audio"] == {
        "changed": True,
        "reencode_frames": 96,
        "reencode_samples": 192000,
    }
    assert any("mix_buses" in text for text in gain_report["reuse"]["explanation"])
    gain_segments = gain_report["segments"]["segments"]
    assert all(entry["keys_match"] for entry in gain_segments)
    assert all(entry["changed_kinds"] == [] for entry in gain_segments)

    noop = change_report(cut, cut, tmp_path)
    assert noop["changed"] is False
    assert noop["reuse"]["no_op"] is True
    assert noop["reuse"]["picture"]["decision"] == "reuse"
    assert noop["reuse"]["audio"]["decision"] == "reuse"
    assert all(value is False for value in noop["reuse"]["classes"].values())
    assert noop["delivery"]["requires_encode"] is False
    assert all(region["cached"] for region in noop["regions"])
    assert all(
        region["explanation"]["code"] == "legacy_cache_hit"
        for region in noop["regions"]
    )
    assert noop == change_report(cut, cut, tmp_path)
    bumped = cut.model_copy(update={"revision": cut.revision + 3})
    assert change_report(cut, bumped, tmp_path) == noop

    captioned = apply(
        cut,
        Captions(
            sequence="main",
            cues=(Cue(span={"start": 18, "end": 30}, text="Hello"),),
        ),
    )
    caption_report = change_report(cut, captioned, tmp_path)
    assert caption_report["reuse"]["subtitles"]["decision"] == "reencode"
    assert caption_report["reuse"]["picture"]["decision"] == "reuse"
    assert caption_report["reuse"]["audio"]["decision"] == "reuse"
    assert caption_report["reuse"]["classes"]["subtitles"] is True
    assert caption_report["reuse"]["classes"]["rasterized_layers"] is False
    assert caption_report["regions"][0]["cached"] is True
    assert caption_report["changed"] is True
    assert any("cue" in text for text in caption_report["reuse"]["explanation"])

    red = cut.asset("red")
    missing_project = apply(
        cut,
        UpdateAsset(
            asset=Asset(
                id="red",
                path="missing.mkv",
                duration=red.duration,
                streams=red.streams,
                info=MediaInfo(),
            )
        ),
    )
    missing_report = change_report(cut, missing_project, tmp_path)
    assert missing_report["dependencies"]["missing_assets"]
    first_region = missing_report["regions"][0]
    assert first_region["cached"] is False
    assert first_region["explanation"]["code"] == "missing_asset"
    assert any(
        reason["code"] == "missing_asset"
        for reason in first_region["explanation"]["reasons"]
    )
    assert missing_report["segments"]["summary"]["full_render_required"] is True
    assert any(
        reason["code"] == "missing_asset"
        for reason in missing_report["segments"]["summary"]["reasons"]
    )
    assert missing_report["changed"] is True
    assert missing_report == change_report(cut, missing_project, tmp_path)


def test_image_content_change_with_restored_mtime_invalidates_frame_cache(tmp_path):
    red_path = tmp_path / "still.bmp"
    blue_path = tmp_path / "blue.bmp"
    Image.new("RGB", (8, 8), (255, 0, 0)).save(red_path)
    Image.new("RGB", (8, 8), (0, 0, 255)).save(blue_path)
    project = Project(sequences=[Sequence(id="main", width=8, height=8, fps=2)])
    project = apply(
        project,
        Register(asset=probe("still", red_path)),
        AddTrack(track="V", kind="video"),
        Place(
            track="V",
            clip={"id": "still-clip", "asset": "still", "span": {"start": 0, "end": 2}},
        ),
    )
    cache = FrameCache(tmp_path)
    cold = cache.seek_frame(project, "main", 0, root=tmp_path)
    assert cold["cached"] is False
    assert cold["rgb"][:3] == bytes((255, 0, 0))
    region = FrameRange(start=0, end=2)
    before = region_dependencies(project, "main", region, tmp_path, preview=True)
    _replace_restoring_stat(red_path, blue_path.read_bytes())
    after = region_dependencies(project, "main", region, tmp_path, preview=True)
    assert after["digest"] != before["digest"]
    stale = cache.lookup(cold["digest"])
    assert stale["cached"] is False and stale["reason"] == "content_changed"
    second = cache.seek_frame(project, "main", 0, root=tmp_path)
    assert second["cached"] is False and second["rendered"] is True
    assert second["digest"] == after["digest"]
    assert second["rgb"][:3] == bytes((0, 0, 255))
    warm = cache.seek_frame(project, "main", 0, root=tmp_path)
    assert warm["cached"] is True
    assert warm["rgb"] == second["rgb"]


def test_media_content_change_with_restored_mtime_invalidates_frame_cache(tmp_path):
    red_path = tmp_path / "red.mkv"
    blue_path = tmp_path / "blue.mkv"
    for path, color in ((red_path, "red"), (blue_path, "blue")):
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=16x16:r=2:d=1",
            "-c:v",
            "ffv1",
            path,
        )
    assert red_path.stat().st_size == blue_path.stat().st_size
    project = Project(sequences=[Sequence(id="main", width=16, height=16, fps=2)])
    project = apply(
        project,
        Register(asset=probe("video", red_path)),
        AddTrack(track="V", kind="video"),
        Place(
            track="V",
            clip={"id": "clip", "asset": "video", "span": {"start": 0, "end": 2}},
        ),
    )
    cache = FrameCache(tmp_path)
    cold = cache.seek_frame(project, "main", 0, root=tmp_path)
    assert cold["cached"] is False
    assert cold["rgb"][0] > cold["rgb"][2] + 100
    region = FrameRange(start=0, end=2)
    before = region_dependencies(project, "main", region, tmp_path, preview=True)
    before_item = next(
        item
        for item in before["kinds"]["source_reads"]["items"]
        if item["id"] == "video-asset:video"
    )
    _replace_restoring_stat(red_path, blue_path.read_bytes())
    after = region_dependencies(project, "main", region, tmp_path, preview=True)
    after_item = next(
        item
        for item in after["kinds"]["source_reads"]["items"]
        if item["id"] == "video-asset:video"
    )
    assert before_item["sha256"] != after_item["sha256"]
    assert after["digest"] != before["digest"]
    stale = cache.lookup(cold["digest"])
    assert stale["cached"] is False and stale["reason"] == "content_changed"
    second = cache.seek_frame(project, "main", 0, root=tmp_path)
    assert second["cached"] is False and second["rendered"] is True
    assert second["digest"] == after["digest"]
    assert second["rgb"][2] > second["rgb"][0] + 100
    warm = cache.seek_frame(project, "main", 0, root=tmp_path)
    assert warm["cached"] is True and warm["rgb"] == second["rgb"]


def test_lut_content_change_with_restored_mtime_invalidates_preview_cache(cut, tmp_path):
    lut_dir = tmp_path / "luts"
    lut_dir.mkdir()
    lut_path = lut_dir / "look.cube"
    neutral = (
        "LUT_3D_SIZE 2\n"
        "0.0 0.0 0.0\n"
        "1.0 0.0 0.0\n"
        "0.0 1.0 0.0\n"
        "1.0 1.0 0.0\n"
        "0.0 0.0 1.0\n"
        "1.0 0.0 1.0\n"
        "0.0 1.0 1.0\n"
        "1.0 1.0 1.0\n"
    )
    inverted = neutral.replace("0.0", "X").replace("1.0", "0.0").replace("X", "1.0")
    assert len(inverted.encode()) == len(neutral.encode())
    lut_path.write_text(neutral, encoding="utf8")
    graded = apply(
        cut,
        Visual(
            track="V1",
            clip_id="base",
            settings=Picture(grade=Grade(lut="luts/look.cube")),
        ),
    )
    cache = FrameCache(tmp_path)
    cold = cache.seek_frame(graded, "main", 10, root=tmp_path)
    assert cold["cached"] is False
    region = FrameRange(start=0, end=48)
    before = region_dependencies(graded, "main", region, tmp_path, preview=True)
    before_lut = next(
        item
        for item in before["kinds"]["source_reads"]["items"]
        if item["role"] == "lut"
    )
    _replace_restoring_stat(lut_path, inverted.encode("utf8"))
    after = region_dependencies(graded, "main", region, tmp_path, preview=True)
    after_lut = next(
        item
        for item in after["kinds"]["source_reads"]["items"]
        if item["role"] == "lut"
    )
    assert before_lut["sha256"] != after_lut["sha256"]
    assert after["digest"] != before["digest"]
    stale = cache.lookup(cold["digest"])
    assert stale["cached"] is False and stale["reason"] == "content_changed"
    assert cold["rgb"][0] > 200
    assert cold["rgb"][1] < 60 and cold["rgb"][2] < 60
    second = cache.seek_frame(graded, "main", 10, root=tmp_path)
    assert second["cached"] is False and second["rendered"] is True
    assert second["digest"] == after["digest"]
    assert second["digest"] != cold["digest"]
    assert second["explanation"]["previous_reason"] == "missing"
    # A changed LUT must change rendered pixels too, not just cache keys:
    # the compositor's parsed-LUT LRU must not keep the old table by mtime.
    assert second["rgb"][0] < 60
    assert second["rgb"][1] > 200 and second["rgb"][2] > 200
    warm = cache.seek_frame(graded, "main", 10, root=tmp_path)
    assert warm["cached"] is True and warm["digest"] == second["digest"]


def test_seek_frame_preview_flag_matches_proxy_content(cut, tmp_path):
    proxy_dir = tmp_path / ".osc" / "proxies"
    proxy_dir.mkdir(parents=True)
    proxy_path = proxy_dir / "red-proxy.mkv"
    shutil.copyfile(tmp_path / "red.mkv", proxy_path)
    proxied = apply(
        cut,
        UpdateAsset(
            asset=_asset_with(cut.asset("red"), proxy=".osc/proxies/red-proxy.mkv")
        ),
    )
    seq = proxied.sequence("main")
    region = FrameRange(start=0, end=48)
    non_preview = region_dependencies(proxied, seq, region, tmp_path, preview=False)
    preview = region_dependencies(proxied, seq, region, tmp_path, preview=True)
    assert non_preview["digest"] != preview["digest"]
    cache = FrameCache(tmp_path)
    cold_stats = {}
    cold = cache.seek_frame(
        proxied, "main", 10, root=tmp_path, preview=False, stats=cold_stats
    )
    assert cold["cached"] is False and cold["rendered"] is True
    assert cold["digest"] == non_preview["digest"]
    assert cold_stats == {"hits": 0, "misses": 1}
    warm_stats = {}
    warm = cache.seek_frame(
        proxied, "main", 10, root=tmp_path, preview=False, stats=warm_stats
    )
    assert warm["cached"] is True and warm["rendered"] is False
    assert warm["digest"] == non_preview["digest"]
    assert warm["rgb"] == cold["rgb"]
    assert warm_stats == {"hits": 1, "misses": 0}

    proxy_stats = {}
    proxy_cold = cache.seek_frame(
        proxied, "main", 10, root=tmp_path, preview=True, stats=proxy_stats
    )
    assert proxy_cold["cached"] is False and proxy_cold["rendered"] is True
    assert proxy_cold["digest"] == preview["digest"]
    assert proxy_stats == {"hits": 0, "misses": 1}
    proxy_warm = cache.seek_frame(
        proxied, "main", 10, root=tmp_path, preview=True
    )
    assert proxy_warm["cached"] is True
    assert proxy_warm["rgb"] == proxy_cold["rgb"]

    assert proxy_cold["rgb"][0] > 200 and proxy_cold["rgb"][2] < 60
    assert proxy_path.stat().st_size == (tmp_path / "blue.mkv").stat().st_size
    # Direct video.frames preview caches key on region_spec; isolate its cache
    # while sharing the proxy directory and prove it also re-renders new bytes.
    from openscissors.video import frames as video_frames

    direct_root = tmp_path / "direct"
    (direct_root / ".osc").mkdir(parents=True)
    (direct_root / ".osc" / "proxies").symlink_to(proxy_dir)
    _, _, spec_before = region_spec(proxied, seq, region, direct_root, preview=True)
    direct_before = list(video_frames(proxied, seq, region, direct_root, preview=True))
    assert direct_before[0][0] > 200 and direct_before[0][2] < 60
    _replace_restoring_stat(proxy_path, (tmp_path / "blue.mkv").read_bytes())
    _, _, spec_after = region_spec(proxied, seq, region, direct_root, preview=True)
    assert spec_after != spec_before
    direct_after = list(video_frames(proxied, seq, region, direct_root, preview=True))
    assert direct_after[0][2] > 200 and direct_after[0][0] < 60
    stale_lookup = cache.lookup(proxy_cold["digest"])
    assert stale_lookup["cached"] is False
    assert stale_lookup["reason"] == "content_changed"
    preview_after = region_dependencies(proxied, seq, region, tmp_path, preview=True)
    assert preview_after["digest"] != preview["digest"]
    stale = cache.seek_frame(proxied, "main", 10, root=tmp_path, preview=True)
    assert stale["digest"] == preview_after["digest"]
    assert stale["digest"] != proxy_cold["digest"]
    assert stale["cached"] is False and stale["rendered"] is True
    assert stale["explanation"]["previous_reason"] == "missing"
    assert stale["rgb"][2] > 200 and stale["rgb"][0] < 60
    still = cache.seek_frame(proxied, "main", 10, root=tmp_path, preview=False)
    assert still["cached"] is True and still["rgb"] == cold["rgb"]


def test_preview_service_reuse_copy_supersedes_running_and_updates_current(cut, tmp_path):
    modes = {"mode": "fast"}
    started = threading.Event()

    def renderer(
        project,
        sequence,
        output,
        *,
        root,
        window,
        preview,
        segmented,
        cancelled,
        progress,
        stats,
    ):
        if modes["mode"] == "block":
            started.set()
            while not cancelled.is_set():
                time.sleep(0.005)
            raise InterruptedError("Render cancelled")
        if cancelled.is_set():
            raise InterruptedError("Render cancelled")
        output.write_bytes(b"preview:" + str(project.revision).encode())

    service = PreviewService(tmp_path, renderer=renderer)
    a_out = tmp_path / "a.mp4"
    first = service.submit(cut, "main", output=a_out, overwrite=True)
    assert service.wait(first["request_id"], timeout=5)["state"] == "done"
    revised = _title_revision(cut)
    modes["mode"] = "block"
    started.clear()
    c_out = tmp_path / "c.mp4"
    running = service.submit(revised, "main", output=c_out, overwrite=True)
    assert started.wait(2)
    b_out = tmp_path / "b.mp4"
    reused = service.submit(cut, "main", output=b_out, overwrite=True)
    assert reused["reused"] is True
    assert reused["current"] is True
    assert reused["source_request"] == first["request_id"]
    assert reused["output"] == str(b_out.resolve())
    assert reused["revision"] == cut.revision
    assert b_out.read_bytes() == a_out.read_bytes()
    settled = service.wait(running["request_id"], timeout=5)
    assert settled["state"] == "cancelled"
    assert settled["cancelled"] is True and settled["stale"] is True
    assert settled["superseded_by"] == reused["request_id"]
    assert not c_out.exists()
    current = service.current(cut)
    assert current["stale"] is False
    assert current["current"]["request_id"] == reused["request_id"]
    assert current["current"]["output"] == str(b_out.resolve())
    assert current["revision_matches"] is True
    stale = service.current(revised)
    assert stale["current"] is None and stale["stale"] is True
    assert stale["last"]["request_id"] == reused["request_id"]
    events = service.events()
    assert any(
        event["event"] == "reused"
        and event["request_id"] == reused["request_id"]
        and event["source_request"] == first["request_id"]
        for event in events
    )
    assert any(
        event["event"] == "cancel_requested"
        and event["request_id"] == running["request_id"]
        and event.get("superseded_by") == reused["request_id"]
        for event in events
    )
    service.close()
