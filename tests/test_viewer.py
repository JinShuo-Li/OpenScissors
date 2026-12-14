import pytest

from openscissors import FrameRange, Project, Sequence
from openscissors.plan import plan
from openscissors.viewer import view


def test_review_page_escapes_untrusted_marker_text(monkeypatch, tmp_path):
    seq = Sequence(
        id="main",
        markers=[dict(id="beat", at=7, text="</script><script>bad()")],
        cues=[dict(span=dict(start=0, end=10), text="Title")],
    )
    monkeypatch.setattr("openscissors.viewer.render", lambda *a, **kw: plan(seq, kw["window"]))
    page = tmp_path / "review #1.html"
    project = Project(sequences=[seq])
    view(project, "main", page, tmp_path, FrameRange(start=5, end=10))
    data = page.read_text()
    assert "</script><script>" not in data
    assert "review%20%231.mp4" in data
    assert '"start": 5' in data
    with pytest.raises(FileExistsError):
        view(project, "main", page, tmp_path)
