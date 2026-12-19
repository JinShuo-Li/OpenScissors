"""Synchronized before/after comparison pages for candidate edits."""

import json
import math
import random
from html import escape
from pathlib import Path
from urllib.parse import quote

from .inspection import inspect as review
from .media import render
from .timing import FrameRange


def resolve_variant(store, spec) -> tuple[object, str]:
    """Resolve current, branch:NAME, rev:N or a bare existing branch name."""
    if not isinstance(spec, str):
        return spec, getattr(spec, "id", "variant")
    if spec in ("current", "HEAD"):
        return store.load(), "current"
    if spec.startswith("branch:"):
        name = spec[len("branch:") :]
        return store.branch(name), name
    if spec.startswith("rev:"):
        try:
            revision = int(spec[len("rev:") :])
        except ValueError as exc:
            raise ValueError("Expected rev:<integer>") from exc
        document = store.document()
        for project in (document.current, *document.undo, *document.redo):
            if project.revision == revision:
                return project, f"rev {revision}"
        raise ValueError(f"Unknown archived revision: {revision}")
    branches = store.branches()
    if spec in branches:
        return branches[spec], spec
    raise ValueError("Unknown variant. Use current, branch:NAME, rev:N or a branch name")


def _lufs(project, root: Path, sequence: str, window: FrameRange) -> float | None:
    try:
        measured = review(
            project,
            root,
            "measure",
            sequence=sequence,
            window=window,
        )
        value = float(measured["lufs"])
    except (ValueError, KeyError, TypeError):
        return None
    return value if math.isfinite(value) else None


def gain_matching(lufs: dict[str, float | None]) -> dict[str, float]:
    """Attenuate louder candidates to the quieter level for monitor-only matching."""
    values = [value for value in lufs.values() if value is not None]
    if len(values) < 2:
        return {key: 0.0 for key in lufs}
    target = min(values)
    return {
        key: round(target - value, 3) if value is not None else 0.0
        for key, value in lufs.items()
    }


def compare(
    store,
    output: Path,
    a,
    b,
    *,
    sequence: str = "main",
    window: FrameRange | None = None,
    blind: bool = False,
    seed: int = 0,
    gain_match: bool = True,
    wipe: bool = False,
    overwrite: bool = False,
    names: tuple[str, str] | None = None,
    root: Path | str | None = None,
    extra=None,
) -> dict:
    """Render two variants and write a synchronized A/B HTML page."""
    output = Path(output)
    if output.suffix.lower() != ".html":
        raise ValueError("Choose an HTML output file")
    if output.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {output}")
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"Output is a directory: {output}")
    root = Path(root).resolve() if root is not None else store.path.parent
    project_a, name_a = resolve_variant(store, a)
    project_b, name_b = resolve_variant(store, b)
    if names:
        name_a, name_b = names
    seq_a = project_a.sequence(sequence)
    resolved_window = (
        FrameRange.model_validate(window)
        if window is not None
        else FrameRange(start=0, end=seq_a.duration_frames)
    )
    from .plan import plan

    resolved = plan(seq_a, resolved_window).window
    previews = {}
    for key in ("a", "b"):
        previews[key] = output.with_name(f"{output.stem}-{key}.mp4")
    for project, key in ((project_a, "a"), (project_b, "b")):
        render(
            project,
            sequence,
            previews[key],
            root=root,
            window=resolved,
            preview=True,
            overwrite=overwrite,
        )
    if callable(extra):
        extra = extra(previews)
    if extra is not None:
        if not isinstance(extra, dict):
            raise ValueError("extra compare data must be a JSON object")
        json.dumps(extra, ensure_ascii=False, allow_nan=False)
    lufs = {
        "a": _lufs(project_a, root, sequence, resolved),
        "b": _lufs(project_b, root, sequence, resolved),
    }
    gains = gain_matching(lufs)
    order_keys = ["a", "b"]
    if blind:
        random.Random(seed).shuffle(order_keys)

    def display_name(key: str, display: int) -> str:
        if blind:
            return f"Variant {display + 1}"
        return name_a if key == "a" else name_b

    order = []
    for display, key in enumerate(order_keys):
        order.append(
            {
                "key": key,
                "name": display_name(key, display),
                "file": quote(previews[key].name),
                "lufs": lufs[key],
                "gain_db": gains[key],
            }
        )
    title = "Variant 1 vs Variant 2" if blind else f"{name_a} vs {name_b}"
    data = {
        "start": resolved.start,
        "end": resolved.end,
        "fps": float(seq_a.fps),
        "blind": blind,
        "seed": seed,
        "order": order,
        "gain_match": gain_match,
        "sequence": sequence,
    }
    if extra is not None:
        data["extra"] = extra
    template = Path(__file__).with_name("compare.html").read_text(encoding="utf8")
    page = (
        template.replace("__TITLE__", escape(title))
        .replace("__REVISION__", escape(f"revision {project_a.revision} / {project_b.revision}"))
        .replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c"))
        .replace("__WIPE_ON__", "checked" if wipe else "")
        .replace("__MATCH_CHECKED__", "checked" if gain_match else "")
        .replace("__REVEAL_CLASS__", "hidden")
    )
    with output.open("w" if overwrite else "x", encoding="utf8") as handle:
        handle.write(page)
    sidecar = {
        "output": str(output),
        "sequence": sequence,
        "window": resolved.model_dump(),
        "blind": blind,
        "seed": seed,
        "order": order_keys,
        "names": {"a": name_a, "b": name_b},
        "previews": {key: str(path) for key, path in previews.items()},
        "lufs": lufs,
        "gain_db": gains,
        "revision": {"a": project_a.revision, "b": project_b.revision},
    }
    if extra is not None:
        sidecar["extra"] = extra
    return sidecar
