"""Generate a portable, offline review page and a sibling preview video."""

import json
from html import escape
from pathlib import Path
from urllib.parse import quote

from .media import render


def view(project, sequence, output: Path, root: Path, window=None, *, overwrite=False):
    if output.suffix.lower() != ".html":
        raise ValueError("Choose an HTML output file")
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    seq = project.sequence(sequence)
    video = output.with_suffix(".mp4")
    p = render(
        project,
        sequence,
        video,
        root=root,
        preview=True,
        window=window,
        overwrite=overwrite,
    )
    meta = dict(
        start=p.window.start,
        end=p.window.end,
        fps=float(p.fps),
        tracks=[
            dict(
                id=t.id,
                kind=t.kind,
                locked=t.locked,
                clips=[
                    dict(
                        id=c.id,
                        asset=c.asset,
                        start=c.span.start,
                        end=c.span.end,
                        enabled=c.enabled,
                        source_in=str(c.source_in),
                    )
                    for c in t.clips
                    if c.span.intersect(p.window)
                ],
            )
            for t in seq.tracks
        ],
        markers=[m.model_dump() for m in seq.markers if p.window.start <= m.at < p.window.end],
    )
    html = Path(__file__).with_name("viewer.html").read_text(encoding="utf8")
    html = (
        html.replace("__VIDEO__", quote(video.name))
        .replace("__TITLE__", escape(f"{seq.id} / revision {project.revision}"))
        .replace("__DATA__", json.dumps(meta).replace("<", "\\u003c"))
    )
    with output.open("w" if overwrite else "x", encoding="utf8") as page:
        page.write(html)
    return {"output": str(output), "preview": str(video), "revision": project.revision}
