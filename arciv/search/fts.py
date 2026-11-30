"""SQLite FTS5 keyword index, kept next to the Chroma vector index.

BM25 over the same chunks Chroma holds, keyed by the same content-addressed
chunk IDs, so the indexer writes both in the same places. Stdlib only: this
module imports nothing from the search extra (loguru is a core dependency).

One file holds every collection. A plain ``chunks`` table has one row per
(collection, chunk ID) with the text and the metadata as JSON; ``chunks_fts``
is an external-content FTS5 table over that text, kept in step by triggers.
Because the collections share one FTS5 table they share its BM25 statistics,
so scores compare across collections the way cosine distances do.
"""

import json
import re
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from loguru import logger

from .constants import FTS_FILENAME, FTS_TOKENIZER

# A query term is kept only if it has a letter or digit: unicode61 drops
# everything else, so a term like "-" or "->" would be an empty phrase.
QUERY_TERM_RE = re.compile(r"[^\W_]")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    collection TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    text TEXT NOT NULL,
    metadata TEXT NOT NULL,
    UNIQUE (collection, chunk_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, content='chunks', content_rowid='id', tokenize='{FTS_TOKENIZER}'
);
CREATE TRIGGER IF NOT EXISTS chunks_after_insert AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts (rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_after_delete AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts (chunks_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
END;
"""

# bm25() is lower-is-better; the score handed out is its negation.
_QUERY_SQL = """
SELECT c.chunk_id, c.text, c.metadata, bm25(chunks_fts)
FROM chunks_fts JOIN chunks AS c ON c.id = chunks_fts.rowid
WHERE chunks_fts MATCH ? AND c.collection = ?
ORDER BY bm25(chunks_fts)
LIMIT ?
"""

_FTS5_PROBE_SQL = "CREATE VIRTUAL TABLE temp.fts5_probe USING fts5(text)"


class FtsUnavailableError(RuntimeError):
    """This Python's SQLite library was built without FTS5."""


def require_fts5() -> None:
    """Check that this Python's SQLite has FTS5.

    Raises:
        FtsUnavailableError: If creating an FTS5 table fails.
    """
    with closing(sqlite3.connect(":memory:")) as conn:
        try:
            conn.execute(_FTS5_PROBE_SQL)
        except sqlite3.OperationalError as exc:
            raise FtsUnavailableError(
                f"Keyword search needs SQLite's FTS5 extension, but SQLite "
                f"{sqlite3.sqlite_version} in this Python ({sys.executable}) does "
                f"not have it: {exc}. Install arciv with a Python whose SQLite "
                "includes FTS5. 'arciv search query --mode vector' works without it."
            ) from exc


def build_match_query(text: str) -> str:
    """Turn free text into an FTS5 query that ORs every term.

    Each whitespace-separated term becomes an FTS5 string, which makes the
    query syntax (AND/OR/NOT/NEAR, ``col:``, ``*``, ``^``, parentheses) inert.
    FTS5 tokenizes a string as a phrase, so ``LCTL_T(KC_ESC)`` or
    ``127.0.0.11`` match their tokens in order. A double quote inside a term
    is doubled, the only escape FTS5 strings have. Terms are ORed so a chunk
    that matches some of them still ranks; BM25 weighs the rare ones up.

    Returns:
        The MATCH expression, or an empty string when no term has a letter
        or digit.
    """
    terms = dict.fromkeys(
        term.lower() for term in text.split() if QUERY_TERM_RE.search(term)
    )
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _drop_if_tokenizer_changed(conn: sqlite3.Connection) -> None:
    """Drop the keyword tables when they were built with another tokenizer.

    FTS5 fixes the tokenizer when the table is created, so a changed
    FTS_TOKENIZER would otherwise never reach an existing index. The indexer
    refills the empty tables from Chroma on the next index/refresh.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'"
    ).fetchone()
    if row is None or f"tokenize='{FTS_TOKENIZER}'" in row[0]:
        return
    logger.info(
        "Keyword index tokenizer changed; dropping it. The next 'arciv search "
        "index' or 'refresh' rebuilds it from the vector index."
    )
    # Dropping a table drops its triggers too.
    conn.executescript("DROP TABLE chunks_fts; DROP TABLE chunks;")


class FtsIndex:
    """BM25 keyword index over the chunks of one collection."""

    def __init__(self, db_dir: Path, collection: str) -> None:
        """Open or create the keyword index file and its schema.

        Args:
            db_dir: Directory holding the search index (Chroma's files too).
            collection: Collection whose chunks this instance reads and writes.

        Raises:
            FtsUnavailableError: If this Python's SQLite has no FTS5.
        """
        require_fts5()
        db_dir.mkdir(parents=True, exist_ok=True)
        self._path = db_dir / FTS_FILENAME
        self._collection = collection
        with self._connect() as conn:
            _drop_if_tokenizer_changed(conn)
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection for one transaction: commit on success, always close."""
        with closing(sqlite3.connect(self._path)) as conn, conn:
            yield conn

    def upsert(
        self, ids: list[str], documents: list[str], metadatas: list[dict]
    ) -> None:
        """Insert chunks. IDs already present are skipped.

        Chunk IDs are content-addressed, so a present ID already has this text.
        """
        rows = [
            (self._collection, chunk_id, document, json.dumps(metadata))
            for chunk_id, document, metadata in zip(
                ids, documents, metadatas, strict=True
            )
        ]
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO chunks (collection, chunk_id, text, metadata) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def delete(self, ids: list[str]) -> None:
        """Delete chunks by ID; unknown IDs and an empty list are no-ops."""
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM chunks WHERE collection = ? AND chunk_id = ?",
                [(self._collection, chunk_id) for chunk_id in ids],
            )

    def ids(self) -> set[str]:
        """Return every chunk ID in the collection."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT chunk_id FROM chunks WHERE collection = ?", (self._collection,)
            )
            return {chunk_id for (chunk_id,) in rows}

    def count(self) -> int:
        """Return the number of chunks in the collection."""
        with self._connect() as conn:
            (total,) = conn.execute(
                "SELECT count(*) FROM chunks WHERE collection = ?", (self._collection,)
            ).fetchone()
            return total

    def query(self, text: str, n_results: int) -> list[tuple[str, str, dict, float]]:
        """Return the best BM25 matches for free text, best first.

        Args:
            text: The user's query; escaped by ``build_match_query``.
            n_results: Maximum number of matches.

        Returns:
            (chunk ID, document, metadata, score) tuples. The score is the
            negated FTS5 bm25(), so higher is better.
        """
        match = build_match_query(text)
        if not match:
            return []
        with self._connect() as conn:
            rows = conn.execute(_QUERY_SQL, (match, self._collection, n_results))
            return [
                (chunk_id, document, json.loads(metadata), -bm25)
                for chunk_id, document, metadata, bm25 in rows
            ]
