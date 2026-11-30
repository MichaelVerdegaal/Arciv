"""Tests for reciprocal rank fusion and the retrieve() seam."""

from pathlib import Path

import numpy as np
import pytest

from arciv.search.constants import SearchMode
from arciv.search.fts import FtsIndex
from arciv.search.retrieval import reciprocal_rank_fusion, rerank, retrieve
from arciv.search.store import Store


def test_rrf_scores_are_summed_reciprocal_ranks() -> None:
    fused = dict(reciprocal_rank_fusion([["a", "b"], ["b", "c"]], k=60))
    assert fused["a"] == pytest.approx(1 / 61)
    assert fused["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert fused["c"] == pytest.approx(1 / 62)


def test_rrf_orders_by_fused_score() -> None:
    fused = reciprocal_rank_fusion([["a", "b", "c"], ["c", "b", "a"], ["b"]])
    assert [key for key, _ in fused] == ["b", "a", "c"]


def test_rrf_ties_go_to_best_single_rank_then_first_seen() -> None:
    # Equal sums at k=0: "deep" at ranks 2 and 6 (1/2 + 1/6), "even" at
    # ranks 3 and 3 (1/3 + 1/3). "deep" has the better single rank.
    first = ["x", "deep", "even"]
    second = ["y", "z", "even", "w", "v", "deep"]
    fused = dict(reciprocal_rank_fusion([first, second], k=0))
    assert fused["deep"] == fused["even"]
    order = [key for key, _ in reciprocal_rank_fusion([first, second], k=0)]
    assert order.index("deep") < order.index("even")

    # Same score and same best rank: the earlier list's item comes first.
    order = [key for key, _ in reciprocal_rank_fusion([["v"], ["k"]])]
    assert order == ["v", "k"]


def test_rrf_k_damps_the_rank_gap() -> None:
    sharp = dict(reciprocal_rank_fusion([["a", "b"]], k=1))
    flat = dict(reciprocal_rank_fusion([["a", "b"]], k=600))
    assert sharp["a"] / sharp["b"] > flat["a"] / flat["b"]


def test_rrf_of_nothing_is_empty() -> None:
    assert reciprocal_rank_fusion([]) == []
    assert reciprocal_rank_fusion([[], []]) == []


class _AxisEmbedder:
    """Two-direction stub: documents about neighbours match queries about vectors.

    The words differ on purpose, so only the vector side links them.
    """

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.array(
            [[1.0, 0.0] if "neighbours" in text else [0.0, 1.0] for text in texts],
            np.float32,
        )

    def embed_query(self, text: str) -> np.ndarray:
        return np.array([[1.0, 0.0] if "vector" in text else [0.0, 1.0]], np.float32)


@pytest.fixture
def indexed(tmp_path: Path) -> tuple[dict[str, Store], dict[str, FtsIndex]]:
    """One collection: a chunk only the vector side finds, one only BM25 finds."""
    store = Store(tmp_path / "db", "notes")
    fts = FtsIndex(tmp_path / "db", "notes")
    ids = ["semantic", "exact", "filler"]
    documents = [
        "nearest neighbours by direction",
        "error ORA-12541 in the log",
        "something else entirely",
    ]
    metadatas = [{"source": f"{chunk_id}.md", "heading": chunk_id} for chunk_id in ids]
    store.upsert(ids, _AxisEmbedder().embed_documents(documents), documents, metadatas)
    fts.upsert(ids, documents, metadatas)
    return {"notes": store}, {"notes": fts}


def test_hybrid_carries_both_ranks(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    candidates = retrieve(
        "vector ORA-12541", SearchMode.HYBRID, stores, fts_indexes, _AxisEmbedder()
    )
    by_id = {c.chunk_id: c for c in candidates}

    assert by_id["semantic"].vector_rank == 1
    assert by_id["semantic"].keyword_rank is None
    assert by_id["semantic"].distance == pytest.approx(0.0, abs=1e-6)
    assert by_id["exact"].keyword_rank == 1
    assert by_id["exact"].vector_rank is not None  # the vector side ranks all three
    assert candidates == sorted(candidates, key=lambda c: -c.score)
    # Found by both retrievers beats found by one.
    assert candidates[0].chunk_id == "exact"


def test_single_modes_rank_one_side(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    keyword = retrieve("ORA-12541", SearchMode.KEYWORD, stores, fts_indexes, None)
    assert [c.chunk_id for c in keyword] == ["exact"]
    assert keyword[0].vector_rank is None and keyword[0].distance is None

    vector = retrieve("vector", SearchMode.VECTOR, stores, {}, _AxisEmbedder())
    assert vector[0].chunk_id == "semantic"
    assert all(c.keyword_rank is None for c in vector)
    assert [c.vector_rank for c in vector] == [1, 2, 3]


def test_depth_caps_the_candidate_list(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    candidates = retrieve(
        "vector ORA-12541",
        SearchMode.HYBRID,
        stores,
        fts_indexes,
        _AxisEmbedder(),
        depth=2,
    )
    assert len(candidates) == 2


def test_embedding_modes_need_an_embedder(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    with pytest.raises(ValueError, match="needs an embedder"):
        retrieve("x", SearchMode.HYBRID, stores, fts_indexes, None)


def test_same_chunk_id_in_two_collections_stays_two_candidates(tmp_path: Path) -> None:
    stores = {}
    fts_indexes = {}
    for name in ("notes", "blog"):
        stores[name] = Store(tmp_path / "db", name)
        fts_indexes[name] = FtsIndex(tmp_path / "db", name)
        document = "shared vector words"
        meta = {"source": "a.md", "heading": "a"}
        stores[name].upsert(
            ["same-id"], _AxisEmbedder().embed_documents([document]), [document], [meta]
        )
        fts_indexes[name].upsert(["same-id"], [document], [meta])

    candidates = retrieve(
        "shared vector", SearchMode.HYBRID, stores, fts_indexes, _AxisEmbedder()
    )
    assert sorted(c.collection for c in candidates) == ["blog", "notes"]
    assert all(c.vector_rank and c.keyword_rank for c in candidates)


class _WordReranker:
    """Stub cross-encoder: scores a chunk by how many query words it contains."""

    def score(self, query: str, passages: list[str]) -> np.ndarray:
        words = query.lower().split()
        return np.array(
            [sum(w in p.lower() for w in words) / len(words) for p in passages],
            np.float32,
        )


def test_retrieve_numbers_its_candidates(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    for mode in SearchMode:
        candidates = retrieve(
            "vector ORA-12541", mode, stores, fts_indexes, _AxisEmbedder()
        )
        assert [c.retrieval_rank for c in candidates] == list(
            range(1, len(candidates) + 1)
        )
        assert all(c.rerank_score is None for c in candidates)


def test_rerank_reorders_the_head_and_keeps_the_tail(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    candidates = retrieve("vector", SearchMode.VECTOR, stores, {}, _AxisEmbedder())
    assert candidates[0].chunk_id == "semantic"
    last = candidates[-1]

    # The last-ranked chunk is the only full match for the query.
    reranked = rerank(last.document, candidates, _WordReranker(), depth=3)
    assert reranked[0].chunk_id == last.chunk_id
    assert reranked[0].retrieval_rank == 3
    assert reranked[0].rerank_score == pytest.approx(1.0)

    # Depth 2 rescores the top two only: the third keeps its place, unscored,
    # even though it is the best match.
    shallow = rerank(last.document, candidates, _WordReranker(), depth=2)
    assert shallow[2].chunk_id == last.chunk_id
    assert shallow[2].rerank_score is None
    assert all(c.rerank_score is not None for c in shallow[:2])


def test_rerank_ties_keep_retrieval_order(
    indexed: tuple[dict[str, Store], dict[str, FtsIndex]],
) -> None:
    stores, fts_indexes = indexed
    candidates = retrieve("vector", SearchMode.VECTOR, stores, {}, _AxisEmbedder())
    reranked = rerank("nothing matches", candidates, _WordReranker())
    assert [c.chunk_id for c in reranked] == [c.chunk_id for c in candidates]
    assert all(c.rerank_score == 0.0 for c in reranked)
