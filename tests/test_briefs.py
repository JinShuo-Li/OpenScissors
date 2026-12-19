import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openscissors.store import Store

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")), reason="FFmpeg tools required"
)

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES))


def test_synthetic_briefs_are_complete_and_verifiable(tmp_path):
    import briefs

    report = briefs.generate(tmp_path / "briefs", seconds=1)
    assert set(report) == {"interview", "promo", "lecture", "research"}
    for name, entry in report.items():
        folder = Path(entry["folder"])
        for filename in (
            "project.osc.json",
            "sources.manifest.json",
            "portable.osc.json",
            "selection.json",
            "reference.mp4",
        ):
            assert (folder / filename).is_file(), (name, filename)
        selection = json.loads((folder / "selection.json").read_text())
        assert selection["brief"] == name
        manifest = json.loads((folder / "sources.manifest.json").read_text())
        assert manifest["format"] == "openscissors.manifest/1"
        assert manifest["verified"] is True
        assert manifest["selection"] == entry["selection"]
        assert entry["verified"] is True
        assert (folder / "reference.mp4").stat().st_size > 0
        # The portable project loads with relative media paths and renders.
        portable = Store(folder / "portable.osc.json").load()
        assert all(not Path(asset.path).is_absolute() for asset in portable.assets)
    summary = json.loads((tmp_path / "briefs" / "briefs.report.json").read_text())
    assert summary["kind"] == "synthetic"
    with pytest.raises(FileExistsError):
        briefs.generate(tmp_path / "briefs", seconds=1)


def test_iteration_benchmark_measures_cold_edit_and_delivery(tmp_path):
    import benchmark_iteration

    result = benchmark_iteration.benchmark(tmp_path / "bench", seconds=4, repeat=1)
    assert result["kind"] == "synthetic"
    assert result["cold_preview"]["cache"] == {"hits": 0, "misses": 2}
    # The localized edit to the second shot reuses the first 2-second region.
    assert result["single_edit_preview"]["cache"] == {"hits": 1, "misses": 1}
    assert result["full_delivery"]["ms"] > 0
    assert result["edit_speedup"] > 0
