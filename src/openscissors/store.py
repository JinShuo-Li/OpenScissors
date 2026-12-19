"""Local single-file projects with bounded undo and optimistic concurrency."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock

from .edit import Operation, apply
from .model import Project
from .timing import Record

HISTORY_LIMIT = 32


class ConflictError(ValueError):
    """The caller's revision is stale."""


class Document(Record):
    current: Project
    undo: tuple[Project, ...] = ()
    redo: tuple[Project, ...] = ()


class Store:
    """Serialize writers and publish each project revision by atomic replacement."""

    def __init__(self, path: Path | str):
        self.path = Path(path).resolve()
        self.lock = FileLock(str(self.path) + ".lock", timeout=10)

    def create(self, project: Project) -> Project:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            if self.path.exists():
                raise FileExistsError(f"Project already exists: {self.path}")
            return self._write(Document(current=project))

    def load(self) -> Project:
        return self._read().current

    def document(self) -> Document:
        """Return the current snapshot together with its undo and redo stacks."""
        with self.lock:
            return self._read()

    def _read(self, expected: int | None = None) -> Document:
        doc = Document.model_validate_json(self.path.read_bytes())
        if expected is not None and doc.current.revision != expected:
            raise ConflictError(f"Expected revision {expected}, found {doc.current.revision}")
        return doc

    def _write(self, doc: Document) -> Project:
        temp = NamedTemporaryFile(dir=self.path.parent, delete=False)
        try:
            with temp:
                temp.write((doc.model_dump_json(indent=2) + "\n").encode())
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, self.path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return doc.current

    def commit(self, *ops: Operation, expected: int | None = None) -> Project:
        with self.lock:
            doc = self._read(expected)
            result = apply(doc.current, *ops)
            if result == doc.current:
                return result
            return self._write(
                Document(current=result, undo=(*doc.undo, doc.current)[-HISTORY_LIMIT:])
            )

    def undo(self, *, expected: int | None = None) -> Project:
        return self._step("undo", "redo", expected)

    def redo(self, *, expected: int | None = None) -> Project:
        return self._step("redo", "undo", expected)

    def _step(self, source: str, target: str, expected: int | None) -> Project:
        with self.lock:
            doc = self._read(expected)
            stack = getattr(doc, source)
            if not stack:
                raise ValueError(f"Nothing to {source}")
            # Never reuse a revision number, even when returning to old content.
            current = stack[-1].model_copy(update={"revision": doc.current.revision + 1})
            return self._write(
                Document(
                    current=current,
                    **{source: stack[:-1], target: (*getattr(doc, target), doc.current)},
                )
            )
