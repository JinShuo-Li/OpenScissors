import pytest

from openscissors.edit import Lock, Move
from openscissors.store import ConflictError, Store


def test_reopen_and_undo_batch_with_revision_check(tmp_path, project):
    store = Store(tmp_path / "cut.osc.json")
    store.create(project)
    with pytest.raises(FileExistsError):
        store.create(project)
    moved = store.commit(
        Move(track="V1", clip_id="one", at=5), Lock(track="V1", locked=True), expected=0
    )
    assert moved.revision == 1
    reopened = Store(store.path)
    assert reopened.load() == moved
    assert reopened.undo(expected=1).sequences == project.sequences
    with pytest.raises(ConflictError):
        store.commit(Lock(track="V1", locked=True), expected=0)
    assert store.redo(expected=2).sequences == moved.sequences
    assert store.load().revision == 3


def test_noop_preserves_redo_and_new_edit_clears_it(tmp_path, project):
    store = Store(tmp_path / "cut.osc.json")
    store.create(project)
    store.commit(Lock(track="V1", locked=True))
    store.undo()
    assert store.commit(Lock(track="V1", locked=False)).revision == 2
    store.redo()
    store.undo()
    store.commit(Move(track="V1", clip_id="one", at=3))
    with pytest.raises(ValueError, match="Nothing to redo"):
        store.redo()


def test_failed_publish_preserves_previous_file(tmp_path, project, monkeypatch):
    store = Store(tmp_path / "cut.osc.json")
    store.create(project)
    before = set(tmp_path.iterdir())

    def fail(*args):
        raise OSError("disk failure")

    monkeypatch.setattr("openscissors.store.os.replace", fail)
    with pytest.raises(OSError, match="disk failure"):
        store.commit(Lock(track="V1", locked=True))
    assert store.load() == project
    assert set(tmp_path.iterdir()) == before
