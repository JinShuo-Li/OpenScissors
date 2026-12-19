import json

import numpy as np
import pytest
from PIL import Image

from openscissors import Asset, FrameRange, Project, Sequence
from openscissors.edit import AddTrack, Place, Register, UpdateAsset, apply
from openscissors.effects import Card, CardText
from openscissors.layers import raster_signature, rasterize
from openscissors.manifest import portable_project, source_manifest, verify
from openscissors.media import probe, render
from openscissors.store import Store
from openscissors.video import frames


def _png(path):
    image = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    for x in range(2):
        for y in range(4):
            image.putpixel((x, y), (255, 0, 0, 255))
    image.save(path)
    return path


def _frame(project, sequence, n, root):
    seq = project.sequence(sequence)
    data = next(frames(project, seq, FrameRange(start=n, end=n + 1), root))
    return np.frombuffer(data, dtype=np.uint8).reshape(seq.height, seq.width, 3)


def test_probe_still_image_and_composite_over_background(tmp_path):
    path = _png(tmp_path / "sticker.png")
    asset = probe("sticker", path)
    assert asset.kind == "image"
    assert asset.duration is None and asset.streams == ("video",)
    assert asset.info.width == 4 and asset.info.height == 4 and asset.info.alpha
    assert len(asset.info.fingerprint) == 64
    project = apply(
        Project(
            sequences=[
                Sequence(id="main", width=4, height=4, fps=2, background="#000080")
            ]
        ),
        Register(asset=asset),
        AddTrack(track="V", kind="video"),
        Place(
            track="V",
            clip={"id": "still", "asset": "sticker", "span": {"start": 0, "end": 4}},
        ),
    )
    red, green, blue = _frame(project, "main", 0, tmp_path)[0, 0]
    assert (int(red), int(green), int(blue)) == (255, 0, 0)
    red, green, blue = _frame(project, "main", 3, tmp_path)[0, 3]
    assert (int(red), int(green), int(blue)) == (0, 0, 128)
    output = tmp_path / "still.mp4"
    render(project, "main", output, root=tmp_path)
    assert output.stat().st_size > 0


def test_animated_images_are_rejected(tmp_path):
    path = tmp_path / "anim.gif"
    frames_ = [
        Image.new("RGB", (4, 4), (255, 0, 0)),
        Image.new("RGB", (4, 4), (0, 0, 255)),
    ]
    frames_[0].save(path, save_all=True, append_images=frames_[1:], duration=100, loop=0)
    with pytest.raises(ValueError, match="Animated"):
        probe("anim", path)


def test_solid_and_card_render_and_cache_buffers_are_reusable(tmp_path):
    card = Card(
        box=(0.1, 0.2, 0.8, 0.6),
        radius=0.05,
        fill="#FF0000FF",
        border="#00FF00FF",
        border_width=0.02,
        lines=(
            CardText(text="AB", size=0.25, color="#FFFFFFFF", weight="bold", align="center"),
        ),
    )
    solid = Asset(id="back", kind="solid", solid="#102030")
    first = Asset(id="card", kind="card", card=card)
    twin = Asset(id="twin", kind="card", card=card)
    assert rasterize(first, 160, 90, tmp_path) is rasterize(first, 160, 90, tmp_path)
    assert rasterize(first, 160, 90, tmp_path) is rasterize(twin, 160, 90, tmp_path)
    assert raster_signature(first, 160, 90, tmp_path) == raster_signature(
        twin, 160, 90, tmp_path
    )
    assert raster_signature(first, 160, 90, tmp_path) != raster_signature(
        first, 90, 160, tmp_path
    )
    assert rasterize(solid, 160, 90, tmp_path) is rasterize(solid, 160, 90, tmp_path)
    project = apply(
        Project(
            sequences=[
                Sequence(id="wide", width=160, height=90, fps=24),
                Sequence(id="tall", width=90, height=160, fps=24),
            ]
        ),
        Register(asset=solid),
        Register(asset=first),
        AddTrack(sequence="wide", track="V1", kind="video"),
        AddTrack(sequence="wide", track="V2", kind="video"),
        AddTrack(sequence="tall", track="V1", kind="video"),
        AddTrack(sequence="tall", track="V2", kind="video"),
    )
    for name in ("wide", "tall"):
        project = apply(
            project,
            Place(
                sequence=name,
                track="V1",
                clip={"id": f"back-{name}", "asset": "back", "span": {"start": 0, "end": 2}},
            ),
            Place(
                sequence=name,
                track="V2",
                clip={"id": f"card-{name}", "asset": "card", "span": {"start": 0, "end": 2}},
            ),
        )
    wide = _frame(project, "wide", 0, tmp_path)
    tall = _frame(project, "tall", 0, tmp_path)
    assert tuple(int(v) for v in wide[0, 0]) == (16, 32, 48)
    assert tuple(int(v) for v in tall[0, 0]) == (16, 32, 48)
    # Interior fill and centered text exist in both aspect ratios at relative positions.
    assert tuple(int(v) for v in wide[25, 30]) == (255, 0, 0)
    assert tuple(int(v) for v in tall[35, 15]) == (255, 0, 0)
    assert np.any(np.all(wide[30:60, 50:110] > 200, axis=2))
    assert np.any(np.all(tall[35:65, 20:70] > 200, axis=2))
    assert rasterize(first, 160, 90, tmp_path).shape == (90, 160, 4)
    assert rasterize(first, 90, 160, tmp_path).shape == (160, 90, 4)
    output = tmp_path / "card.mp4"
    render(project, "wide", output, root=tmp_path, window=FrameRange(start=0, end=1))
    assert output.exists()
    updated = apply(
        project,
        UpdateAsset(
            asset=Asset(
                id="card",
                kind="card",
                card=card.model_copy(update={"fill": "#0000FFFF"}),
            )
        ),
    )
    changed = _frame(updated, "wide", 0, tmp_path)
    assert tuple(int(v) for v in changed[25, 30]) == (0, 0, 255)
    assert tuple(int(v) for v in wide[25, 30]) == (255, 0, 0)


def test_native_asset_validation(tmp_path):
    with pytest.raises(ValueError, match="card definition"):
        Asset(id="bad", kind="card")
    with pytest.raises(ValueError, match="no path"):
        Asset(id="bad", kind="solid", solid="#ffffff", path="a.png")
    with pytest.raises(ValueError, match="unbounded"):
        Asset(id="bad", kind="image", path="a.png", duration=1)
    with pytest.raises(ValueError, match="fit inside"):
        Card(box=(0.5, 0.5, 0.6, 0.6))
    with pytest.raises(ValueError, match="greater than 0"):
        CardText(size=0)
    with pytest.raises(ValueError, match="audio stream"):
        Project(
            assets=[Asset(id="card", kind="card", card=Card())],
            sequences=[
                Sequence(
                    id="main",
                    tracks=[
                        {
                            "id": "A",
                            "kind": "audio",
                            "clips": [
                                {"id": "c", "asset": "card", "span": {"start": 0, "end": 2}}
                            ],
                        }
                    ],
                )
            ],
        )


def test_manifest_portable_and_verify_with_embedded_assets(tmp_path):
    project = apply(
        Project(
            sequences=[
                Sequence(id="main", width=64, height=48, fps=24),
            ]
        ),
        Register(asset=Asset(id="bg", kind="solid", solid="#112233")),
        Register(asset=Asset(id="card", kind="card", card=Card(lines=(CardText(text="Hi"),)))),
        AddTrack(track="V1", kind="video"),
        Place(
            track="V1",
            clip={"id": "bg", "asset": "bg", "span": {"start": 0, "end": 12}},
        ),
    )
    manifest = source_manifest(project, tmp_path)
    assert [entry["kind"] for entry in manifest["assets"]] == ["solid", "card"]
    assert all(entry["verified"] and entry["duration"] is None for entry in manifest["assets"])
    assert verify(project, tmp_path)["ok"] is True
    saved, report = portable_project(project, tmp_path, tmp_path / "portable.osc.json")
    assert {entry["id"] for entry in report["embedded"]} == {"bg", "card"}
    assert report["relative"] == [] and report["external"] == []
    assert saved.asset("card").card == project.asset("card").card


def test_cli_import_apply_and_render_native_layers(tmp_path, capsys, monkeypatch):
    from openscissors.cli import main

    path = _png(tmp_path / "art.png")
    store = Store(tmp_path / "project.osc.json")
    store.create(Project(sequences=[Sequence(id="main", width=32, height=24, fps=24)]))
    monkeypatch.chdir(tmp_path)
    assert main(["-p", str(store.path), "import", "art", str(path)]) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["asset"]["kind"] == "image"
    batch = [
        {"op": "register", "asset": {"id": "card", "kind": "card", "card": {
            "box": [0.1, 0.1, 0.8, 0.8],
            "lines": [{"text": "OK", "size": 0.2}],
        }}},
        {"op": "register", "asset": {"id": "bg", "kind": "solid", "solid": "#000000"}},
        {"op": "track", "track": "V1", "kind": "video"},
        {"op": "track", "track": "V2", "kind": "video"},
        {"op": "place", "track": "V1", "clip": {
            "id": "bg", "asset": "bg", "span": {"start": 0, "end": 2},
        }},
        {"op": "place", "track": "V2", "clip": {
            "id": "art", "asset": "art", "span": {"start": 0, "end": 1},
        }},
    ]
    batch_path = tmp_path / "batch.json"
    batch_path.write_text(json.dumps(batch))
    assert main(["-p", str(store.path), "apply", str(batch_path)]) == 0
    assert json.loads(capsys.readouterr().out)["revision"] == 2
    output = tmp_path / "out.mp4"
    assert main(["-p", str(store.path), "render", str(output)]) == 0
    assert json.loads(capsys.readouterr().out)["frames"] == 2
    assert output.exists()
