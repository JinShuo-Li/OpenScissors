"""Local single-file projects with bounded undo and optimistic concurrency."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock

from .edit import Operation, _change, apply
from .model import Id, Project
from .timing import Record

HISTORY_LIMIT = 32


class ConflictError(ValueError):
    """The caller's revision is stale."""


class Document(Record):
    current: Project
    undo: tuple[Project, ...] = ()
    redo: tuple[Project, ...] = ()
    branches: dict[Id, Project] = {}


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
            result = apply(doc.current, *ops, root=self.path.parent)
            if result == doc.current:
                return result
            return self._write(
                Document(current=result, undo=(*doc.undo, doc.current)[-HISTORY_LIMIT:])
            )

    def commit_component(self, edit, *, expected: int | None = None):
        """Plan and commit one component edit atomically, returning its report."""
        from .components import plan_component

        with self.lock:
            doc = self._read(expected)
            plan = plan_component(doc.current, self.path.parent, edit)
            if plan.project == doc.current:
                result = doc.current
                report = {**plan.report, "revision": doc.current.revision, "changed": False}
                return result, report
            result = _change(plan.project, revision=doc.current.revision + 1)
            self._write(
                Document(current=result, undo=(*doc.undo, doc.current)[-HISTORY_LIMIT:])
            )
            report = {**plan.report, "revision": result.revision, "changed": True}
            return result, report

    def create_branch(self, name: str, *, expected: int | None = None) -> Project:
        """Snapshot the current revision into a disposable candidate branch."""
        with self.lock:
            doc = self._read(expected)
            if name in doc.branches:
                raise ValueError(f"Branch already exists: {name}")
            branch = doc.current
            branches = {**doc.branches, name: branch}
            self._write(_change(doc, branches=branches))
            return branch

    def branch(self, name: str) -> Project:
        with self.lock:
            doc = self._read()
            if name not in doc.branches:
                raise ValueError(f"Unknown branch: {name}")
            return doc.branches[name]

    def branches(self) -> dict[str, Project]:
        with self.lock:
            return dict(self._read().branches)

    def branch_commit(
        self, name: str, *ops: Operation, expected: int | None = None
    ) -> Project:
        """Apply edits to a branch without touching the active revision."""
        with self.lock:
            doc = self._read()
            if name not in doc.branches:
                raise ValueError(f"Unknown branch: {name}")
            branch = doc.branches[name]
            if expected is not None and branch.revision != expected:
                raise ConflictError(
                    f"Expected revision {expected}, found {branch.revision}"
                )
            result = apply(branch, *ops, root=self.path.parent)
            if result == branch:
                return result
            branches = {**doc.branches, name: result}
            self._write(_change(doc, branches=branches))
            return result

    def branch_delete(self, name: str) -> int:
        with self.lock:
            doc = self._read()
            if name not in doc.branches:
                raise ValueError(f"Unknown branch: {name}")
            branches = {key: value for key, value in doc.branches.items() if key != name}
            self._write(_change(doc, branches=branches))
            return doc.current.revision

    def promote(
        self, name: str, *, expected: int | None = None, remove: bool = False
    ) -> Project:
        """Publish a branch as a new active revision, optionally discarding it."""
        with self.lock:
            doc = self._read(expected)
            if name not in doc.branches:
                raise ValueError(f"Unknown branch: {name}")
            branch = doc.branches[name]
            branches = (
                {key: value for key, value in doc.branches.items() if key != name}
                if remove
                else doc.branches
            )
            if branch == doc.current:
                if remove:
                    self._write(_change(doc, branches=branches))
                return doc.current
            published = _change(branch, revision=doc.current.revision + 1)
            self._write(
                Document(
                    current=published,
                    undo=(*doc.undo, doc.current)[-HISTORY_LIMIT:],
                    branches=branches,
                )
            )
            return published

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
