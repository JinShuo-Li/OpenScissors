import json

import pytest

from openscissors.compare import compare, gain_matching
from openscissors.store import Store


def test_gain_matching_attenuates_louder_variant_only():
    gains = gain_matching({"a": -14.0, "b": -20.0})
    assert gains == {"a": -6.0, "b": 0.0}
    assert gain_matching({"a": None, "b": -20.0}) == {"a": 0.0, "b": 0.0}
    assert gain_matching({"a": -10.0, "b": -10.0}) == {"a": 0.0, "b": 0.0}


def test_compare_page_embeds_synchronized_playback_and_blind_order(media_cut, tmp_path):
    store = Store(tmp_path / "cut.osc.json")
    store.create(media_cut)
    store.create_branch("quiet")
    store.branch_commit(
        "quiet",
        dict(op="mix", settings=dict(gain_db=-6)),
    )
    result = compare(
        store,
        tmp_path / "review.html",
        "current",
        "branch:quiet",
        window={"start": 0, "end": 24},
    )
    assert result["window"] == {"start": 0, "end": 24}
    assert result["order"] == ["a", "b"]
    assert result["names"] == {"a": "current", "b": "quiet"}
    assert result["lufs"]["a"] is not None and result["lufs"]["b"] is not None
    assert result["lufs"]["a"] > result["lufs"]["b"]
    assert result["gain_db"]["b"] == 0.0
    assert result["gain_db"]["a"] < -1.0
    page = (tmp_path / "review.html").read_text()
    assert "review-a.mp4" in page and "review-b.mp4" in page
    assert "current vs quiet" in page
    for key in ("a", "b"):
        assert (tmp_path / f"review-{key}.mp4").is_file()

    blind = compare(
        store,
        tmp_path / "blind.html",
        "current",
        "branch:quiet",
        window={"start": 0, "end": 24},
        blind=True,
        seed=7,
        wipe=True,
    )
    assert sorted(blind["order"]) == ["a", "b"]
    assert blind["order"] == compare(
        store,
        tmp_path / "blind2.html",
        "current",
        "branch:quiet",
        window={"start": 0, "end": 24},
        blind=True,
        seed=7,
    )["order"]
    blind_page = (tmp_path / "blind.html").read_text()
    assert "Variant 1 vs Variant 2" in blind_page
    assert "quiet" not in blind_page
    assert blind["names"] == {"a": "current", "b": "quiet"}
    assert "checked" in blind_page.split('id="wipe-mode"')[1].split(">")[0]
    with pytest.raises(FileExistsError):
        compare(
            store,
            tmp_path / "blind.html",
            "current",
            "branch:quiet",
            window={"start": 0, "end": 24},
        )
    compare(
        store,
        tmp_path / "blind.html",
        "current",
        "branch:quiet",
        window={"start": 0, "end": 24},
        overwrite=True,
    )


def test_compare_resolves_revisions_and_rejects_unknown_variants(media_cut, tmp_path):
    store = Store(tmp_path / "cut.osc.json")
    store.create(media_cut)
    original_revision = media_cut.revision
    store.commit(dict(op="background", color="navy"))
    result = compare(
        store,
        tmp_path / "rev.html",
        "current",
        f"rev:{original_revision}",
        window={"start": 0, "end": 4},
        gain_match=False,
    )
    assert result["revision"] == {
        "a": original_revision + 1,
        "b": original_revision,
    }
    assert result["gain_db"] == {"a": 0.0, "b": 0.0}
    with pytest.raises(ValueError, match="Unknown variant"):
        compare(store, tmp_path / "x.html", "missing", "current")


def test_compare_cli(media_cut, tmp_path, capsys, monkeypatch):
    from openscissors.cli import main

    store = Store(tmp_path / "cut.osc.json")
    store.create(media_cut)
    store.create_branch("candidate")
    monkeypatch.chdir(tmp_path)
    args = [
        "-p",
        str(store.path),
        "compare",
        "review.html",
        "current",
        "branch:candidate",
        "--range",
        "0",
        "4",
        "--blind",
        "--seed",
        "3",
        "--no-gain-match",
    ]
    assert main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["blind"] is True and output["seed"] == 3
    assert (tmp_path / "review.html").is_file()
    assert (tmp_path / "review-a.mp4").is_file()
    assert (tmp_path / "review-b.mp4").is_file()
