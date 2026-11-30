"""Tests for the retrieval evaluation suite.

The metric math and the harness run everywhere; the actual quality-floor
test needs the downloaded model, like the embedder tests.
"""

from pathlib import Path

import numpy as np
import pytest

from arciv.search.constants import (
    MODEL_DIR,
    ONNX_FILENAME,
    RERANK_MODEL_DIR,
    RERANK_ONNX_FILENAME,
    TOKENIZER_FILENAME,
    SearchMode,
)
from arciv.search.embedder import OnnxEmbedder
from arciv.search.fts import FtsIndex
from arciv.search.reranker import Reranker
from arciv.search.store import Store
from evals.run import (
    CORPUS_DIR,
    MODES,
    QUERY_SETS,
    QueryResult,
    aggregate,
    build_index,
    evaluate,
    load_queries,
)

MODEL_PATH = MODEL_DIR / ONNX_FILENAME
TOKENIZER_PATH = MODEL_DIR / TOKENIZER_FILENAME
RERANK_MODEL_PATH = RERANK_MODEL_DIR / RERANK_ONNX_FILENAME
RERANK_TOKENIZER_PATH = RERANK_MODEL_DIR / TOKENIZER_FILENAME


class _HashEmbedder:
    """Deterministic bag-of-words stub: no semantics, just working plumbing."""

    _DIM = 32

    def _vectors(self, texts: list[str]) -> np.ndarray:
        vectors = np.zeros((len(texts), self._DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for token in text.lower().split():
                vectors[row, hash(token) % self._DIM] += 1.0
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.clip(norms, a_min=1e-12, a_max=None)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._vectors(texts)

    def embed_query(self, text: str) -> np.ndarray:
        return self._vectors([text])


class _LengthReranker:
    """Prefers shorter chunks: no relevance, just a different order."""

    def score(self, query: str, passages: list[str]) -> np.ndarray:
        return np.array([1.0 / (1 + len(p)) for p in passages], dtype=np.float32)


def _index(tmp_path: Path, embedder: object) -> tuple[Store, FtsIndex]:
    store = Store(tmp_path / "db", "eval")
    fts = FtsIndex(tmp_path / "db", "eval")
    build_index(CORPUS_DIR, embedder, store, fts)
    return store, fts


def test_gold_queries_reference_existing_corpus_files() -> None:
    paraphrase = load_queries(QUERY_SETS["paraphrase"])
    keyword = load_queries(QUERY_SETS["keyword"])
    assert len(paraphrase) >= 20
    assert len(keyword) >= 10

    corpus_files = {p.name for p in CORPUS_DIR.glob("*.md")}
    covered = set()
    for queries in (paraphrase, keyword):
        assert len({entry["query"] for entry in queries}) == len(queries)
        for entry in queries:
            expected = entry["source"]
            expected = [expected] if isinstance(expected, str) else expected
            for source in expected:
                assert source in corpus_files, f"{source} missing from corpus"
            covered.update(expected)
    # Every corpus file should be exercised by at least one query.
    assert covered == corpus_files


def test_aggregate_metrics_math() -> None:
    def result(rank: int | None, seconds: float) -> QueryResult:
        return QueryResult(
            query="q", expected=["a.md"], ranked_sources=[], rank=rank, seconds=seconds
        )

    metrics = aggregate(
        [result(1, 0.01), result(2, 0.02), result(6, 0.03), result(None, 0.10)]
    )
    assert metrics["queries"] == 4
    assert metrics["hit@1"] == 0.25
    assert metrics["hit@3"] == 0.5
    assert metrics["hit@5"] == 0.5
    assert metrics["mrr"] == round((1 + 1 / 2 + 1 / 6 + 0) / 4, 3)
    assert metrics["mean_ms"] == 40.0
    assert metrics["p95_ms"] == 100.0  # nearest rank: the slowest of four

    assert aggregate([]) == {
        "queries": 0,
        "hit@1": 0.0,
        "hit@3": 0.0,
        "hit@5": 0.0,
        "mrr": 0.0,
        "mean_ms": 0.0,
        "p95_ms": 0.0,
    }


def test_empty_corpus_is_a_clear_error(tmp_path: Path) -> None:
    empty_corpus = tmp_path / "corpus"
    empty_corpus.mkdir()
    store = Store(tmp_path / "db", "eval")
    fts = FtsIndex(tmp_path / "db", "eval")
    with pytest.raises(ValueError, match="produced no chunks"):
        build_index(empty_corpus, _HashEmbedder(), store, fts)


@pytest.mark.parametrize("mode", MODES)
def test_harness_runs_end_to_end_with_stub_embedder(
    tmp_path: Path, mode: SearchMode
) -> None:
    embedder = _HashEmbedder()
    store, fts = _index(tmp_path, embedder)
    for path in QUERY_SETS.values():
        queries = load_queries(path)
        results = evaluate(queries, mode, embedder, store, fts)

        assert len(results) == len(queries)
        for result in results:
            assert result.rank is None or result.rank >= 1
            assert result.seconds > 0
        aggregate(results)  # must not raise on real result shapes


def test_harness_reranks_with_a_stub_reranker(tmp_path: Path) -> None:
    embedder = _HashEmbedder()
    store, fts = _index(tmp_path, embedder)
    queries = load_queries(QUERY_SETS["paraphrase"])
    plain = evaluate(queries, SearchMode.HYBRID, embedder, store, fts)
    reranked = evaluate(
        queries, SearchMode.HYBRID, embedder, store, fts, _LengthReranker()
    )
    assert len(reranked) == len(plain)
    # Same candidates, another order: the reranker reached the ranking.
    assert [r.ranked_sources for r in reranked] != [r.ranked_sources for r in plain]
    assert all(
        sorted(a.ranked_sources) == sorted(b.ranked_sources)
        for a, b in zip(plain, reranked, strict=True)
    )


@pytest.mark.skipif(
    not (MODEL_PATH.exists() and TOKENIZER_PATH.exists()),
    reason=f"Model files not found at {MODEL_DIR}; run 'arciv search download' first.",
)
def test_retrieval_quality_floor(tmp_path: Path) -> None:
    """Conservative floors, plus the hybrid contract.

    Hybrid must not rank worse than vector-only on paraphrases, and must rank
    better on exact-term queries.
    """
    embedder = OnnxEmbedder(model_path=MODEL_PATH, tokenizer_path=TOKENIZER_PATH)
    store, fts = _index(tmp_path, embedder)

    def metrics(set_name: str, mode: SearchMode) -> dict:
        queries = load_queries(QUERY_SETS[set_name])
        return aggregate(evaluate(queries, mode, embedder, store, fts))

    for mode in (SearchMode.VECTOR, SearchMode.HYBRID):
        paraphrase = metrics("paraphrase", mode)
        assert paraphrase["hit@5"] >= 0.75, (mode, paraphrase)
        assert paraphrase["hit@1"] >= 0.5, (mode, paraphrase)
        assert paraphrase["mrr"] >= 0.6, (mode, paraphrase)

    assert (
        metrics("paraphrase", SearchMode.HYBRID)["mrr"]
        >= metrics("paraphrase", SearchMode.VECTOR)["mrr"]
    )
    assert (
        metrics("keyword", SearchMode.HYBRID)["mrr"]
        > metrics("keyword", SearchMode.VECTOR)["mrr"]
    )


@pytest.mark.skipif(
    not (
        MODEL_PATH.exists()
        and TOKENIZER_PATH.exists()
        and RERANK_MODEL_PATH.exists()
        and RERANK_TOKENIZER_PATH.exists()
    ),
    reason="Embedding or reranker model missing; run 'arciv search download' first.",
)
def test_reranking_never_lowers_mrr(tmp_path: Path) -> None:
    embedder = OnnxEmbedder(model_path=MODEL_PATH, tokenizer_path=TOKENIZER_PATH)
    reranker = Reranker(RERANK_MODEL_PATH, RERANK_TOKENIZER_PATH)
    store, fts = _index(tmp_path, embedder)

    for set_name, path in QUERY_SETS.items():
        queries = load_queries(path)
        plain = aggregate(evaluate(queries, SearchMode.HYBRID, embedder, store, fts))
        reranked = aggregate(
            evaluate(queries, SearchMode.HYBRID, embedder, store, fts, reranker)
        )
        assert reranked["mrr"] >= plain["mrr"], (set_name, plain, reranked)
