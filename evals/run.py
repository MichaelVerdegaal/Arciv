"""Retrieval-quality evaluation for `arciv search`.

Indexes the fixture corpus in evals/corpus through the real pipeline
(chunk -> embed -> Chroma + FTS5) into a throwaway database, runs every gold
query set in vector, keyword and hybrid mode, each with and without the
cross-encoder reranker, and scores file-level retrieval: did the file that
answers the query show up, and how high? Each row also reports mean and p95
query latency (retrieval plus reranking, models already loaded); the header
reports how long each model took to load, which every CLI query pays once.

Two query sets, reported separately:
- paraphrase (queries.json): natural-language rewordings, which favour the
  vector side.
- keyword (queries_keyword.json): exact identifiers, names, error strings
  and numbers, which favour the keyword side.

Requires the embedding model (run `arciv search download` once); without the
reranker model the rerank rows are skipped. Fully offline.

Usage:
    uv run python -m evals.run [--json]
"""

import argparse
import json
import math
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from arciv.cli.output import EXIT_NOINPUT, EXIT_OK
from arciv.cli.search import _load_embedder, _load_reranker
from arciv.search.constants import CANDIDATE_DEPTH, SearchMode
from arciv.search.embedder import OnnxEmbedder
from arciv.search.fts import FtsIndex
from arciv.search.indexer import index_directory
from arciv.search.reranker import Reranker
from arciv.search.retrieval import rerank, retrieve
from arciv.search.store import Store

EVALS_DIR = Path(__file__).parent
CORPUS_DIR = EVALS_DIR / "corpus"
QUERY_SETS: dict[str, Path] = {
    "paraphrase": EVALS_DIR / "queries.json",
    "keyword": EVALS_DIR / "queries_keyword.json",
}
# Report order: the old behaviour first, then each side, then the fusion.
MODES: tuple[SearchMode, ...] = (
    SearchMode.VECTOR,
    SearchMode.KEYWORD,
    SearchMode.HYBRID,
)
COLLECTION = "eval"


@dataclass
class QueryResult:
    """Outcome of one gold query: the sources retrieved and the gold rank."""

    query: str
    expected: list[str]
    ranked_sources: list[str]
    rank: int | None  # 1-based rank of the first expected source, None = miss
    seconds: float = 0.0  # retrieval plus reranking, models already loaded


def load_queries(path: Path) -> list[dict]:
    """Load one gold query set."""
    return json.loads(path.read_text(encoding="utf-8"))


def build_index(
    corpus: Path, embedder: OnnxEmbedder, store: Store, fts: FtsIndex
) -> None:
    """Index the corpus into the store and the keyword index.

    Raises:
        ValueError: If the corpus produced no chunks (querying an empty
            store would only yield a cryptic Chroma error).
    """
    index_directory(corpus, embedder, store, fts)
    if store.count() == 0:
        raise ValueError(f"Corpus at {corpus} produced no chunks to evaluate.")


def evaluate(
    queries: list[dict],
    mode: SearchMode,
    embedder: OnnxEmbedder,
    store: Store,
    fts: FtsIndex,
    reranker: Reranker | None = None,
) -> list[QueryResult]:
    """Score every gold query against an index built by ``build_index``.

    Uses the CLI's own candidate list (``retrieve`` at CANDIDATE_DEPTH, then
    ``rerank`` when a reranker is given), so a relevant file ranked poorly
    still gets a reciprocal-rank score instead of counting as a hard miss.
    """
    results = []
    for entry in queries:
        expected = entry["source"]
        expected = [expected] if isinstance(expected, str) else list(expected)
        started = time.perf_counter()
        candidates = retrieve(
            entry["query"],
            mode,
            {COLLECTION: store},
            {COLLECTION: fts},
            embedder,
            depth=CANDIDATE_DEPTH,
        )
        if reranker is not None:
            candidates = rerank(entry["query"], candidates, reranker)
        seconds = time.perf_counter() - started
        ranked = _ranked_sources([c.metadata for c in candidates])
        results.append(
            QueryResult(
                query=entry["query"],
                expected=expected,
                ranked_sources=ranked,
                rank=_rank_of_expected(ranked, expected),
                seconds=seconds,
            )
        )
    return results


def _ranked_sources(metadatas: list[dict]) -> list[str]:
    """Deduplicate chunk metadata to source files, best rank first."""
    ranked: list[str] = []
    for meta in metadatas:
        if meta["source"] not in ranked:
            ranked.append(meta["source"])
    return ranked


def _rank_of_expected(ranked: list[str], expected: list[str]) -> int | None:
    """Return the 1-based rank of the first expected source, or None."""
    for position, source in enumerate(ranked, start=1):
        if source in expected:
            return position
    return None


def aggregate(results: list[QueryResult]) -> dict:
    """Compute hit@k, MRR and query latency (mean, p95) over all query results."""
    total = len(results)
    if total == 0:
        return {
            "queries": 0,
            "hit@1": 0.0,
            "hit@3": 0.0,
            "hit@5": 0.0,
            "mrr": 0.0,
            "mean_ms": 0.0,
            "p95_ms": 0.0,
        }

    def hit_at(k: int) -> float:
        return sum(1 for r in results if r.rank is not None and r.rank <= k) / total

    mrr = sum(1 / r.rank for r in results if r.rank is not None) / total
    # Nearest-rank p95: with 15-26 queries per set this is the slowest or
    # second-slowest query, not an interpolated value.
    seconds = sorted(r.seconds for r in results)
    p95 = seconds[math.ceil(0.95 * total) - 1]
    return {
        "queries": total,
        "hit@1": round(hit_at(1), 3),
        "hit@3": round(hit_at(3), 3),
        "hit@5": round(hit_at(5), 3),
        "mrr": round(mrr, 3),
        "mean_ms": round(statistics.mean(seconds) * 1000, 1),
        "p95_ms": round(p95 * 1000, 1),
    }


def _run_label(mode: SearchMode, reranked: bool) -> str:
    return f"{mode.value}+rerank" if reranked else mode.value


def main(argv: list[str] | None = None) -> int:
    """Run the evaluation and print a report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the report as one JSON object instead of text",
    )
    args = parser.parse_args(argv)

    started = time.perf_counter()
    embedder = _load_embedder()
    if embedder is None:
        return EXIT_NOINPUT
    load_ms = {"embedder": round((time.perf_counter() - started) * 1000)}
    started = time.perf_counter()
    reranker = _load_reranker()
    if reranker is not None:
        load_ms["reranker"] = round((time.perf_counter() - started) * 1000)

    runs = [(mode, False) for mode in MODES]
    if reranker is not None:
        runs += [(mode, True) for mode in MODES]
    # The CLI's default: hybrid, reranked when the model is there.
    default_run = _run_label(SearchMode.HYBRID, reranker is not None)

    query_sets = {name: load_queries(path) for name, path in QUERY_SETS.items()}
    results: dict[str, dict[str, list[QueryResult]]] = {}
    with tempfile.TemporaryDirectory(prefix="arciv-search-eval-") as tmp:
        db_dir = Path(tmp) / "db"
        store = Store(db_dir, COLLECTION)
        fts = FtsIndex(db_dir, COLLECTION)
        try:
            build_index(CORPUS_DIR, embedder, store, fts)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return EXIT_NOINPUT
        # Untimed first pass: ONNX and Chroma are slower on their first call.
        evaluate(
            query_sets["paraphrase"][:1],
            SearchMode.HYBRID,
            embedder,
            store,
            fts,
            reranker,
        )
        for set_name, queries in query_sets.items():
            results[set_name] = {
                _run_label(mode, reranked): evaluate(
                    queries,
                    mode,
                    embedder,
                    store,
                    fts,
                    reranker if reranked else None,
                )
                for mode, reranked in runs
            }

    if args.json:
        print(
            json.dumps(
                {
                    "load_ms": load_ms,
                    **{
                        set_name: {
                            label: {
                                "metrics": aggregate(run_results),
                                "per_query": [
                                    {
                                        "query": r.query,
                                        "expected": r.expected,
                                        "rank": r.rank,
                                        "top": r.ranked_sources[:5],
                                    }
                                    for r in run_results
                                ],
                            }
                            for label, run_results in by_run.items()
                        }
                        for set_name, by_run in results.items()
                    },
                },
                ensure_ascii=False,
            )
        )
        return EXIT_OK

    print(
        "model load: "
        + ", ".join(f"{name} {ms} ms" for name, ms in load_ms.items())
        + "\n"
    )
    columns = ("queries", "hit@1", "hit@3", "hit@5", "mrr", "mean_ms", "p95_ms")
    print("\t".join(("set", "mode", *columns)))
    for set_name, by_run in results.items():
        for label, run_results in by_run.items():
            metrics = aggregate(run_results)
            print("\t".join((set_name, label, *(str(metrics[c]) for c in columns))))

    # Misses for the default run only; --json has every run's ranks.
    for set_name, by_run in results.items():
        imperfect = sorted(
            (r for r in by_run[default_run] if r.rank != 1),
            key=lambda r: (r.rank is not None, -(r.rank or 0)),
        )
        if imperfect:
            print(f"\n{set_name}, {default_run}, not ranked first:")
            for r in imperfect:
                label = f"rank {r.rank}" if r.rank is not None else "MISS"
                print(f"  [{label}] {r.query!r}")
                print(
                    f"          expected {', '.join(r.expected)}; got {r.ranked_sources[:3]}"
                )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
