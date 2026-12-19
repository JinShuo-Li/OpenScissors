import numpy as np
import pysubs2
import pytest

from openscissors import Project, Sequence
from openscissors.captions import encode
from openscissors.components import _cleanup_dropped_created, _delete_plan
from openscissors.composite import layer, transition
from openscissors.effects import Card, Picture, Transition
from openscissors.model import Asset, Clip, ComponentInstance, OwnedField, Track


def _solids():
    a = np.zeros((20, 30, 3), np.uint8)
    a[:] = (220, 20, 20)
    b = np.zeros((20, 30, 3), np.uint8)
    b[:] = (20, 20, 220)
    return a, b


def test_directional_wipe_and_push_map_corners_consistently():
    a, b = _solids()
    half = 15
    vertical_half = 10
    cases = {
        "left-to-right": (
            (np.s_[:, :half], b[:, :half]),
            (np.s_[:, half:], a[:, half:]),
        ),
        "right-to-left": (
            (np.s_[:, -half:], b[:, -half:]),
            (np.s_[:, :-half], a[:, :-half]),
        ),
        "top-to-bottom": (
            (np.s_[:vertical_half, :], b[:vertical_half, :]),
            (np.s_[vertical_half:, :], a[vertical_half:, :]),
        ),
        "bottom-to-top": (
            (np.s_[-vertical_half:, :], b[-vertical_half:, :]),
            (np.s_[:-vertical_half, :], a[:-vertical_half, :]),
        ),
    }
    for direction, ((revealed, expected), (retained, old)) in cases.items():
        wiped = transition(a, b, "wipe", 0.5, direction=direction)
        assert np.array_equal(wiped[revealed], expected), direction
        assert np.array_equal(wiped[retained], old), direction
        pushed = transition(a, b, "push", 0.5, feather=0.2, direction=direction)
        assert pushed.shape == a.shape
        start = transition(a, b, "wipe", 0, feather=0.2, direction=direction)
        end = transition(a, b, "wipe", 1, feather=0.2, direction=direction)
        assert np.array_equal(start, a) and np.array_equal(end, b)
        origin = transition(a, b, "push", 0, feather=0.2, direction=direction)
        finish = transition(a, b, "push", 1, feather=0.2, direction=direction)
        assert np.array_equal(origin, a) and np.array_equal(finish, b)
    reverse = transition(a, b, "wipe", 0.5, direction="right-to-left")
    forward = transition(a, b, "wipe", 0.5, direction="left-to-right")
    assert np.array_equal(reverse, np.flip(forward, axis=1))
    assert Transition(kind="wipe", direction="top-to-bottom").direction == "top-to-bottom"
    with pytest.raises(ValueError, match="Unsupported transition direction"):
        transition(a, b, "wipe", 0.5, direction="diagonal")


def test_picture_optical_fields_are_deterministic_and_frame_aware():
    src = np.zeros((48, 64, 3), np.uint8)
    src[16:32, 24:40] = (255, 255, 255)
    base = np.zeros_like(src)
    grain = Picture(grain=0.08, grain_seed=7)
    first = layer(base, src, grain, 3, None)
    again = layer(base, src, grain, 3, None)
    other = layer(base, src, grain, 4, None)
    assert np.array_equal(first, again)
    assert not np.array_equal(first, other)
    assert np.abs(first.astype(np.int16) - src.astype(np.int16)).mean() > 0.2

    clean = layer(base, src, Picture(), 3, None)
    assert np.array_equal(clean, src)

    halated = layer(base, src, Picture(halation=0.8, halation_radius=0.05), 0, None)
    assert np.array_equal(halated[:, :, 0], src[:, :, 0]) is False
    # Outside shadow area stays black; around bright edge red bleed exceeds green.
    assert halated[:4, :4].max() == 0
    ring = halated[14:18, 22:26].astype(np.int16)
    assert ring[:, :, 0].mean() > ring[:, :, 1].mean()
    assert ring[:, :, 1].mean() > ring[:, :, 2].mean()

    diffused = layer(base, src, Picture(diffusion=0.6, diffusion_radius=0.05), 0, None)
    soft = diffused[12:20, 20:28]
    assert 0 < soft.max() < 255
    assert diffused[0, 0].max() == 0
    with pytest.raises(ValueError):
        Picture(grain=0.6)
    with pytest.raises(ValueError):
        Picture(diffusion_radius=0)


def test_caption_horizontal_margin_encodes_to_ass_margins():
    seq = Sequence(
        id="main",
        styles=[
            {"name": "Default"},
            {"name": "Vertical", "margin": 60, "margin_x": 120},
        ],
        cues=[
            {"text": "Wide", "span": {"start": 0, "end": 10}, "style": "Vertical"},
        ],
    )
    raw = pysubs2.SSAFile.from_string(encode(seq, "ass"), format_="ass")
    assert raw.styles["Default"].marginl == 0
    assert raw.styles["Default"].marginr == 0
    assert raw.styles["Vertical"].marginl == 120
    assert raw.styles["Vertical"].marginr == 120
    assert raw.styles["Vertical"].marginv == 60
    with pytest.raises(ValueError):
        Sequence(id="main", styles=[{"name": "Bad", "margin_x": -1}])


def _owned_asset_fields(asset):
    dumped = asset.model_dump(mode="json")
    return [
        OwnedField(path=f"assets/{asset.id}/{key}", value=value, existed=False)
        for key, value in dumped.items()
    ]


def test_created_assets_referenced_by_preserved_clips_are_kept():
    asset = Asset(id="card", kind="card", card=Card())
    project = Project(
        assets=[asset],
        sequences=[
            Sequence(
                id="main",
                width=64,
                height=48,
                tracks=[
                    Track(
                        id="V1",
                        kind="video",
                        clips=[
                            Clip(
                                id="title",
                                asset="card",
                                span={"start": 0, "end": 12},
                            )
                        ],
                    )
                ],
            )
        ],
    )
    doc = project.model_dump(mode="json")
    dropped = _owned_asset_fields(asset)
    assert _cleanup_dropped_created(doc, dropped) == []
    assert [item["id"] for item in doc["assets"]] == ["card"]

    instance = ComponentInstance(
        id="title-instance",
        component="graphics.opening_title",
        version="1.0.0",
        fields=tuple(dropped),
    )
    with_component = Project.model_validate(
        {**project.model_dump(mode="json"), "components": [instance.model_dump(mode="json")]}
    )
    updated, report = _delete_plan(with_component, with_component.components[0])
    assert [item.id for item in updated.assets] == ["card"]
    assert {"object": "assets/card", "reason": "referenced"} in report["preserved"]

    unreferenced = Project(assets=[asset], sequences=[Sequence(id="main")])
    instance = instance.model_copy(update={"fields": tuple(dropped)})
    unreferenced = Project.model_validate(
        {
            **unreferenced.model_dump(mode="json"),
            "components": [instance.model_dump(mode="json")],
        }
    )
    cleaned, cleaned_report = _delete_plan(unreferenced, unreferenced.components[0])
    assert cleaned.assets == ()
    assert cleaned_report["removed_objects"][0]["object"]["id"] == "card"


def test_push_motion_blur_blurs_only_requested_push_transition():
    h, w = 24, 32
    ramp = np.linspace(0, 255, w, dtype=np.uint8)
    a = np.repeat(np.repeat(ramp[None, :], h, axis=0)[:, :, None], 3, axis=2)
    b = np.repeat(np.repeat(ramp[::-1][None, :], h, axis=0)[:, :, None], 3, axis=2)
    sharp = transition(a, b, "push", 0.5)
    blurred = transition(a, b, "push", 0.5, motion_blur=0.8)
    assert blurred.shape == sharp.shape
    assert np.array_equal(blurred, transition(a, b, "push", 0.5, motion_blur=0.8))
    assert np.abs(blurred.astype(np.int16) - sharp.astype(np.int16)).mean() > 0.5
    vertical = transition(
        a, b, "push", 0.5, direction="top-to-bottom", motion_blur=0.6
    )
    assert vertical.shape == a.shape
    assert np.array_equal(transition(a, b, "push", 0, motion_blur=0.8), a)
    assert np.array_equal(transition(a, b, "push", 1, motion_blur=0.8), b)
    with pytest.raises(ValueError, match="push"):
        transition(a, b, "wipe", 0.5, motion_blur=0.5)
    with pytest.raises(ValueError):
        Transition(kind="push", motion_blur=1.5)
