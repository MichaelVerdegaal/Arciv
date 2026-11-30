"""Retrieval-quality evaluation for `arciv search`.

Indexes the fixture corpus in evals/corpus through the real pipeline
(chunk -> embed -> Chroma + FTS5) into a throwaway database, runs every gold
query set in vector, keyword and hybrid mode, and scores file-level
retrieval: did the file that answers the query show up, and how high?

Two query sets, reported separately:
- paraphrase (queries.json): natural-language rewordings, which favour the
  vector side.
- keyword (queries_keyword.json): exact identifiers, names, error strings
  and numbers, which favour the keyword side.

Requires the embedding model (run `arciv search download` once). Fully offline.

Usage:
    uv run python -m evals.run [--json]
"""

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from arciv.cli.output import EXIT_NOINPUT, EXIT_OK
from arciv.cli.search import _load_embedder
from arciv.search.constants import CANDIDATE_DEPTH, SearchMode
from arciv.search.embedder import OnnxEmbedder
from arciv.search.fts import FtsIndex
from arciv.search.indexer import index_directory
from arciv.search.retrieval import retrieve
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
) -> list[QueryResult]:
    """Score every gold query against an index built by ``build_index``.

    Uses the CLI's own candidate list (``retrieve`` at CANDIDATE_DEPTH), so
    a relevant file ranked poorly still gets a reciprocal-rank score instead
    of counting as a hard miss.
    """
    results = []
    for entry in queries:
        expected = entry["source"]
        expected = [expected] if isinstance(expected, str) else list(expected)
        candidates = retrieve(
            entry["query"],
            mode,
            {COLLECTION: store},
            {COLLECTION: fts},
            embedder,
            depth=CANDIDATE_DEPTH,
        )
        ranked = _ranked_sources([c.metadata for c in candidates])
        results.append(
            QueryResult(
                query=entry["query"],
                expected=expected,
                ranked_sources=ranked,
                rank=_rank_of_expected(ranked, expected),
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
    """Compute hit@k and MRR over all query results."""
    total = len(results)
    if total == 0:
        return {"queries": 0, "hit@1": 0.0, "hit@3": 0.0, "hit@5": 0.0, "mrr": 0.0}

    def hit_at(k: int) -> float:
        return sum(1 for r in results if r.rank is not None and r.rank <= k) / total

    mrr = sum(1 / r.rank for r in results if r.rank is not None) / total
    return {
        "queries": total,
        "hit@1": round(hit_at(1), 3),
        "hit@3": round(hit_at(3), 3),
        "hit@5": round(hit_at(5), 3),
        "mrr": round(mrr, 3),
    }


def main(argv: list[str] | None = None) -> int:
    """Run the evaluation and print a report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the report as one JSON object instead of text",
    )
    args = parser.parse_args(argv)

    embedder = _load_embedder()
    if embedder is None:
        return EXIT_NOINPUT

    query_sets = {name: load_queries(path) for name, path in QUERY_SETS.items()}
    results: dict[str, dict[SearchMode, list[QueryResult]]] = {}
    with tempfile.TemporaryDirectory(prefix="arciv-search-eval-") as tmp:
        db_dir = Path(tmp) / "db"
        store = Store(db_dir, COLLECTION)
        fts = FtsIndex(db_dir, COLLECTION)
        try:
            build_index(CORPUS_DIR, embedder, store, fts)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return EXIT_NOINPUT
        for set_name, queries in query_sets.items():
            results[set_name] = {
                mode: evaluate(queries, mode, embedder, store, fts) for mode in MODES
            }

    if args.json:
        print(
            json.dumps(
                {
                    set_name: {
                        mode.value: {
                            "metrics": aggregate(mode_results),
                            "per_query": [
                                {
                                    "query": r.query,
                                    "expected": r.expected,
                                    "rank": r.rank,
                                    "top": r.ranked_sources[:5],
                                }
                                for r in mode_results
                            ],
                        }
                        for mode, mode_results in by_mode.items()
                    }
                    for set_name, by_mode in results.items()
                },
                ensure_ascii=False,
            )
        )
        return EXIT_OK

    columns = ("queries", "hit@1", "hit@3", "hit@5", "mrr")
    print("\t".join(("set", "mode", *columns)))
    for set_name, by_mode in results.items():
        for mode, mode_results in by_mode.items():
            metrics = aggregate(mode_results)
            print(
                "\t".join((set_name, mode.value, *(str(metrics[c]) for c in columns)))
            )

    # Misses for the default mode only; --json has every mode's ranks.
    for set_name, by_mode in results.items():
        imperfect = sorted(
            (r for r in by_mode[SearchMode.HYBRID] if r.rank != 1),
            key=lambda r: (r.rank is not None, -(r.rank or 0)),
        )
        if imperfect:
            print(f"\n{set_name}, hybrid, not ranked first:")
            for r in imperfect:
                label = f"rank {r.rank}" if r.rank is not None else "MISS"
                print(f"  [{label}] {r.query!r}")
                print(
                    f"          expected {', '.join(r.expected)}; got {r.ranked_sources[:3]}"
                )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
