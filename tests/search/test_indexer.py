"""Tests for stale-chunk cleanup and pruning in the indexer."""

from pathlib import Path

import numpy as np
import pytest

from arciv.search.fts import FtsIndex
from arciv.search.indexer import index_directory
from arciv.search.store import Store


class _FakeEmbedder:
    def __init__(self) -> None:
        self.embedded_texts: list[str] = []
        self.calls = 0

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        self.embedded_texts.extend(texts)
        self.calls += 1
        return np.zeros((len(texts), 4), dtype=np.float32)


class _MemoryStore:
    """Minimal in-memory stand-in for Store: tracks id -> source."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def upsert(self, ids, embeddings, documents, metadatas) -> None:
        for chunk_id, meta in zip(ids, metadatas, strict=True):
            self.data[chunk_id] = meta["source"]

    def ids_by_source(self) -> dict[str, list[str]]:
        grouped: dict[str, list[str]] = {}
        for chunk_id, source in self.data.items():
            grouped.setdefault(source, []).append(chunk_id)
        return grouped

    def sources(self) -> set[str]:
        return set(self.data.values())

    def delete(self, ids: list[str]) -> None:
        for chunk_id in ids:
            self.data.pop(chunk_id, None)


@pytest.fixture
def fts(tmp_path: Path) -> FtsIndex:
    """Keyword index outside the walked notes (the walk only reads *.md)."""
    return FtsIndex(tmp_path / "fts-db", "test")


def test_reindex_unchanged_file_is_a_noop(tmp_path: Path, fts: FtsIndex) -> None:
    (tmp_path / "a.md").write_text("# T\n\nstable content\n", encoding="utf-8")
    store = _MemoryStore()
    index_directory(tmp_path, _FakeEmbedder(), store, fts)
    before = dict(store.data)
    index_directory(tmp_path, _FakeEmbedder(), store, fts)
    assert store.data == before


def test_editing_a_file_removes_stale_chunks(tmp_path: Path, fts: FtsIndex) -> None:
    note = tmp_path / "a.md"
    note.write_text("# T\n\noriginal content\n", encoding="utf-8")
    store = _MemoryStore()
    index_directory(tmp_path, _FakeEmbedder(), store, fts)
    old_ids = set(store.data)

    note.write_text("# T\n\ncompletely different content\n", encoding="utf-8")
    index_directory(tmp_path, _FakeEmbedder(), store, fts)
    assert not old_ids & set(store.data)
    assert store.data  # new chunks present


def test_emptied_file_removes_all_its_chunks(tmp_path: Path, fts: FtsIndex) -> None:
    note = tmp_path / "a.md"
    note.write_text("# T\n\nsome content\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# B\n\nkeep me\n", encoding="utf-8")
    store = _MemoryStore()
    index_directory(tmp_path, _FakeEmbedder(), store, fts)

    note.write_text("", encoding="utf-8")
    index_directory(tmp_path, _FakeEmbedder(), store, fts)
    assert store.sources() == {"b.md"}


def test_prune_removes_deleted_files_by_default(tmp_path: Path, fts: FtsIndex) -> None:
    gone = tmp_path / "gone.md"
    gone.write_text("# G\n\nbye\n", encoding="utf-8")
    (tmp_path / "kept.md").write_text("# K\n\nhello\n", encoding="utf-8")
    store = _MemoryStore()
    index_directory(tmp_path, _FakeEmbedder(), store, fts)
    gone.unlink()

    _, _, pruned = index_directory(tmp_path, _FakeEmbedder(), store, fts, prune=False)
    assert pruned == 0
    assert "gone.md" in store.sources()  # opt-out keeps deleted files

    _, _, pruned = index_directory(tmp_path, _FakeEmbedder(), store, fts)
    assert pruned > 0
    assert store.sources() == {"kept.md"}


def test_unchanged_files_are_not_reembedded(tmp_path: Path, fts: FtsIndex) -> None:
    (tmp_path / "a.md").write_text("# T\n\nstable content\n", encoding="utf-8")
    store = _MemoryStore()
    embedder = _FakeEmbedder()

    _, chunks, _ = index_directory(tmp_path, embedder, store, fts)
    assert chunks == len(embedder.embedded_texts) > 0

    embedder.embedded_texts.clear()
    _, chunks, _ = index_directory(tmp_path, embedder, store, fts)
    assert chunks == 0
    assert embedder.embedded_texts == []  # no inference for unchanged files


def test_only_changed_chunks_are_reembedded(tmp_path: Path, fts: FtsIndex) -> None:
    (tmp_path / "a.md").write_text("# A\n\nkeep me as is\n", encoding="utf-8")
    edited = tmp_path / "b.md"
    edited.write_text("# B\n\nfirst body\n\n# B2\n\nsecond body\n", encoding="utf-8")
    store = _MemoryStore()
    embedder = _FakeEmbedder()
    index_directory(tmp_path, embedder, store, fts)

    edited.write_text("# B\n\nfirst body\n\n# B2\n\nedited body\n", encoding="utf-8")
    embedder.embedded_texts.clear()
    _, chunks, _ = index_directory(tmp_path, embedder, store, fts)

    # Only the edited chunk of the edited file is embedded again.
    assert chunks == 1
    assert embedder.embedded_texts == ["b > B2\n\nedited body"]


def test_flush_window_does_not_change_what_is_stored(
    tmp_path: Path, fts: FtsIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tiny flush window must write exactly what one big pass writes."""
    for i in range(5):
        (tmp_path / f"n{i}.md").write_text(f"# T{i}\n\nbody {i}\n", encoding="utf-8")

    unbounded = _MemoryStore()
    one_pass = index_directory(tmp_path, _FakeEmbedder(), unbounded, fts)

    monkeypatch.setattr("arciv.search.indexer.FLUSH_CHUNKS", 2)
    windowed_store = _MemoryStore()
    windowed_embedder = _FakeEmbedder()
    windowed = index_directory(
        tmp_path,
        windowed_embedder,
        windowed_store,
        FtsIndex(tmp_path / "fts-db-2", "test"),
    )

    assert windowed == one_pass
    assert windowed_store.data == unbounded.data
    assert windowed_embedder.calls > 1  # the window actually flushed mid-run


def test_prune_is_skipped_when_no_files_found(tmp_path: Path, fts: FtsIndex) -> None:
    (tmp_path / "a.md").write_text("# T\n\ncontent\n", encoding="utf-8")
    store = _MemoryStore()
    index_directory(tmp_path, _FakeEmbedder(), store, fts)

    empty = tmp_path / "empty"
    empty.mkdir()
    files, chunks, pruned = index_directory(
        empty, _FakeEmbedder(), store, fts, prune=True
    )
    assert (files, chunks, pruned) == (0, 0, 0)
    assert store.sources() == {"a.md"}


def _chroma_ids(store: Store) -> set[str]:
    return {chunk_id for ids in store.ids_by_source().values() for chunk_id in ids}


def test_keyword_index_follows_chroma_through_edits_and_prunes(
    tmp_path: Path,
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    edited = notes / "a.md"
    edited.write_text("# A\n\nfirst body\n\n# A2\n\nsecond body\n", encoding="utf-8")
    gone = notes / "gone.md"
    gone.write_text("# G\n\nsoon deleted\n", encoding="utf-8")
    store = Store(tmp_path / "db", "notes")
    fts = FtsIndex(tmp_path / "db", "notes")

    index_directory(notes, _FakeEmbedder(), store, fts)
    assert fts.ids() == _chroma_ids(store)
    assert len(fts.ids()) == 3

    edited.write_text("# A\n\nfirst body\n\n# A2\n\nedited body\n", encoding="utf-8")
    index_directory(notes, _FakeEmbedder(), store, fts)
    assert fts.ids() == _chroma_ids(store)
    assert [hit[1] for hit in fts.query("edited", 5)] == ["a > A2\n\nedited body"]
    assert fts.query("second", 5) == []

    gone.unlink()
    index_directory(notes, _FakeEmbedder(), store, fts, prune=False)
    assert fts.ids() == _chroma_ids(store)  # kept on both sides
    assert len(fts.query("deleted", 5)) == 1

    _, _, pruned = index_directory(notes, _FakeEmbedder(), store, fts)
    assert pruned == 1
    assert fts.ids() == _chroma_ids(store)
    assert fts.query("deleted", 5) == []


def test_keyword_index_is_backfilled_from_chroma(tmp_path: Path) -> None:
    """An index built before keyword search gets its FTS data without re-embedding."""
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# A\n\nrestic backup\n", encoding="utf-8")
    (notes / "b.md").write_text("# B\n\nqmk flash\n", encoding="utf-8")
    store = Store(tmp_path / "db", "notes")
    index_directory(notes, _FakeEmbedder(), store, FtsIndex(tmp_path / "old", "notes"))

    fresh = FtsIndex(tmp_path / "db", "notes")  # empty: the pre-FTS state
    embedder = _FakeEmbedder()
    _, chunks, _ = index_directory(notes, embedder, store, fresh)

    assert chunks == 0
    assert embedder.embedded_texts == []
    assert fresh.ids() == _chroma_ids(store)
    hit = fresh.query("qmk", 5)[0]
    assert hit[1].endswith("qmk flash")
    assert hit[2]["source"] == "b.md"


def test_keyword_chunks_chroma_lacks_are_dropped(tmp_path: Path) -> None:
    """A run that died between the Chroma and the FTS delete is repaired."""
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# A\n\nbody\n", encoding="utf-8")
    store = Store(tmp_path / "db", "notes")
    fts = FtsIndex(tmp_path / "db", "notes")
    index_directory(notes, _FakeEmbedder(), store, fts)
    fts.upsert(["orphan"], ["left behind"], [{"source": "x.md", "heading": "x"}])

    index_directory(notes, _FakeEmbedder(), store, fts)
    assert "orphan" not in fts.ids()
    assert fts.ids() == _chroma_ids(store)
