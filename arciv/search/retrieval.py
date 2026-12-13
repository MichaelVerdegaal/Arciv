"""Vector, keyword and hybrid retrieval over the search index.

``retrieve`` is the single entry point for the CLI and the evals. It returns a
ranked candidate list that is deeper than any result limit, so ``rerank`` can
reorder its head with a cross-encoder before the caller cuts it to size.

Hybrid mode fuses the vector and keyword rankings with reciprocal rank fusion
(RRF). RRF uses only ranks, so cosine distances and BM25 scores never need to
be put on one scale.
"""

from collections.abc import Hashable
from dataclasses import dataclass, replace

from .constants import CANDIDATE_DEPTH, RERANK_DEPTH, RRF_K, SearchMode
from .embedder import OnnxEmbedder
from .fts import FtsIndex
from .reranker import Reranker
from .store import Store


@dataclass
class Candidate:
    """One retrieved chunk and how each retriever ranked it."""

    collection: str
    chunk_id: str
    document: str
    metadata: dict
    # What the list is sorted by, higher is better: the RRF score (hybrid),
    # cosine similarity (vector) or negated FTS5 bm25 (keyword).
    score: float
    # 1-based ranks in each retriever's list; None when it did not return
    # the chunk (or did not run).
    vector_rank: int | None = None
    keyword_rank: int | None = None
    # Cosine distance, when the vector retriever returned the chunk.
    distance: float | None = None
    # 1-based position in retrieve()'s list, kept when rerank() reorders it.
    retrieval_rank: int | None = None
    # Cross-encoder relevance (0-1); None when the chunk was not reranked.
    rerank_score: float | None = None


def reciprocal_rank_fusion[K: Hashable](
    rankings: list[list[K]], k: int = RRF_K
) -> list[tuple[K, float]]:
    """Fuse ranked lists into one, best first.

    Each item scores ``sum(1 / (k + rank))`` over the lists it appears in
    (rank is 1-based). Ties go to the item with the better single rank, then
    to the one that appeared first (earlier list first).

    Args:
        rankings: Ranked lists of item keys, best first, no duplicates within
            one list.
        k: Damping constant: higher values flatten the gap between ranks.

    Returns:
        (key, fused score) pairs, highest score first.
    """
    scores: dict[K, float] = {}
    best_rank: dict[K, int] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            best_rank[key] = min(best_rank.get(key, rank), rank)
    return sorted(scores.items(), key=lambda item: (-item[1], best_rank[item[0]]))


def retrieve(
    text: str,
    mode: SearchMode,
    stores: dict[str, Store],
    fts_indexes: dict[str, FtsIndex],
    embedder: OnnxEmbedder | None,
    depth: int = CANDIDATE_DEPTH,
) -> list[Candidate]:
    """Return up to ``depth`` candidate chunks for a query, best first.

    Vector mode reads ``stores`` with ``embedder``; keyword mode reads
    ``fts_indexes``; hybrid reads both, each ``depth`` deep, and fuses them.

    Args:
        text: The query text.
        mode: Which retrievers to run.
        stores: Chroma stores by collection name.
        fts_indexes: Keyword indexes by collection name.
        embedder: Query embedder; may be None in keyword mode.
        depth: Candidates taken from each retriever and returned at most.

    Raises:
        ValueError: If a mode that embeds the query gets no embedder.
    """
    if mode is SearchMode.KEYWORD:
        candidates = _keyword_ranking(text, fts_indexes, depth)
    elif embedder is None:
        raise ValueError(f"{mode.value} retrieval needs an embedder")
    elif mode is SearchMode.VECTOR:
        candidates = _vector_ranking(text, stores, embedder, depth)
    else:
        candidates = _fuse(
            _vector_ranking(text, stores, embedder, depth),
            _keyword_ranking(text, fts_indexes, depth),
            depth,
        )
    for rank, candidate in enumerate(candidates, start=1):
        candidate.retrieval_rank = rank
    return candidates


def rerank(
    text: str,
    candidates: list[Candidate],
    reranker: Reranker,
    depth: int = RERANK_DEPTH,
) -> list[Candidate]:
    """Reorder the top ``depth`` candidates by cross-encoder relevance.

    The reranker reads each chunk as stored, heading breadcrumb included:
    keeping it scored better on the evals than the bare body. Candidates past
    ``depth`` follow the reranked head in retrieval order, without a rerank
    score. Equal scores keep retrieval order.

    Args:
        text: The query text.
        candidates: ``retrieve``'s list, best first.
        reranker: Cross-encoder that scores (query, chunk) pairs.
        depth: How many of the top candidates to rescore.

    Returns:
        The same candidates, head reordered, with ``rerank_score`` set on it.
    """
    head, tail = candidates[:depth], candidates[depth:]
    scores = reranker.score(text, [c.document for c in head])
    order = sorted(range(len(head)), key=lambda i: -scores[i])
    return [replace(head[i], rerank_score=float(scores[i])) for i in order] + tail


def _fuse(
    vector: list[Candidate], keyword: list[Candidate], depth: int
) -> list[Candidate]:
    """Fuse the vector and keyword rankings with RRF, keeping both ranks."""
    # Chunk IDs are content-addressed per collection, so two collections can
    # hold the same ID; the collection is part of the key.
    vector_by_key = {(c.collection, c.chunk_id): c for c in vector}
    keyword_by_key = {(c.collection, c.chunk_id): c for c in keyword}
    fused = reciprocal_rank_fusion([list(vector_by_key), list(keyword_by_key)])

    candidates = []
    for key, score in fused[:depth]:
        keyword_hit = keyword_by_key.get(key)
        base = vector_by_key.get(key) or keyword_by_key[key]
        candidates.append(
            replace(
                base,
                score=score,
                keyword_rank=keyword_hit.keyword_rank if keyword_hit else None,
            )
        )
    return candidates


def _vector_ranking(
    text: str, stores: dict[str, Store], embedder: OnnxEmbedder, depth: int
) -> list[Candidate]:
    """Rank chunks across collections by cosine distance to the query.

    One model embeds every collection, so distances compare across them.
    """
    query_embedding = embedder.embed_query(text)
    hits: list[Candidate] = []
    for name, store in stores.items():
        n_results = min(depth, store.count())
        if n_results == 0:
            continue
        ids, documents, metadatas, distances = store.query(query_embedding, n_results)
        hits.extend(
            Candidate(
                collection=name,
                chunk_id=chunk_id,
                document=document,
                metadata=metadata,
                score=1.0 - distance,
                distance=distance,
            )
            for chunk_id, document, metadata, distance in zip(
                ids[0], documents[0], metadatas[0], distances[0], strict=True
            )
        )
    hits.sort(key=lambda hit: -hit.score)
    hits = hits[:depth]
    for rank, hit in enumerate(hits, start=1):
        hit.vector_rank = rank
    return hits


def _keyword_ranking(
    text: str, fts_indexes: dict[str, FtsIndex], depth: int
) -> list[Candidate]:
    """Rank chunks across collections by BM25.

    The collections share one FTS5 table and its statistics, so scores
    compare across them.
    """
    hits = [
        Candidate(
            collection=name,
            chunk_id=chunk_id,
            document=document,
            metadata=metadata,
            score=score,
        )
        for name, fts in fts_indexes.items()
        for chunk_id, document, metadata, score in fts.query(text, depth)
    ]
    hits.sort(key=lambda hit: -hit.score)
    hits = hits[:depth]
    for rank, hit in enumerate(hits, start=1):
        hit.keyword_rank = rank
    return hits
