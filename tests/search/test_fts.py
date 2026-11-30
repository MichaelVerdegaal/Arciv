"""Tests for the SQLite FTS5 keyword index."""

import sqlite3
from pathlib import Path

import pytest

import arciv.search.fts as fts_module
from arciv.search.fts import (
    FtsIndex,
    FtsUnavailableError,
    build_match_query,
    require_fts5,
)


def _meta(source: str, line: int = 1) -> dict:
    return {"source": source, "heading": source, "index": 0, "line": line}


@pytest.fixture
def fts(tmp_path: Path) -> FtsIndex:
    return FtsIndex(tmp_path / "db", "notes")


def test_round_trip(fts: FtsIndex) -> None:
    fts.upsert(
        ids=["a0", "b0"],
        documents=["restic backup to the bucket", "docker network inspect appnet"],
        metadatas=[_meta("a.md", 3), _meta("b.md")],
    )
    assert fts.count() == 2
    assert fts.ids() == {"a0", "b0"}

    hits = fts.query("restic", 5)
    assert [
        (chunk_id, document, metadata) for chunk_id, document, metadata, _ in hits
    ] == [("a0", "restic backup to the bucket", _meta("a.md", 3))]
    assert hits[0][3] > 0  # negated bm25: higher is better

    fts.delete(["a0", "unknown-id"])
    assert fts.ids() == {"b0"}
    assert fts.query("restic", 5) == []


def test_existing_ids_are_left_alone(fts: FtsIndex) -> None:
    """IDs are content-addressed, so a second upsert of one ID is a no-op."""
    fts.upsert(["a0"], ["first text"], [_meta("a.md")])
    fts.upsert(["a0"], ["first text"], [_meta("a.md")])
    assert fts.count() == 1
    assert len(fts.query("first", 5)) == 1


def test_collections_are_separate(tmp_path: Path) -> None:
    notes = FtsIndex(tmp_path / "db", "notes")
    blog = FtsIndex(tmp_path / "db", "blog")
    # Same relative path and text in two roots gives the same chunk ID.
    notes.upsert(["same-id"], ["shared words"], [_meta("a.md")])
    blog.upsert(["same-id"], ["shared words"], [_meta("a.md")])
    blog.upsert(["blog-only"], ["blog words"], [_meta("b.md")])

    assert notes.ids() == {"same-id"}
    assert blog.ids() == {"same-id", "blog-only"}
    assert [hit[0] for hit in notes.query("words", 5)] == ["same-id"]

    blog.delete(["same-id"])
    assert notes.ids() == {"same-id"}


def test_terms_are_ored(fts: FtsIndex) -> None:
    fts.upsert(
        ["both", "one"],
        ["espresso grinder dial", "espresso shot"],
        [_meta("a.md"), _meta("b.md")],
    )
    hits = [hit[0] for hit in fts.query("grinder espresso", 5)]
    assert hits == ["both", "one"]  # the chunk matching one term still ranks


def test_porter_stemming_matches_word_forms(fts: FtsIndex) -> None:
    fts.upsert(["a0"], ["a nightly backup that was restored"], [_meta("a.md")])
    assert [hit[0] for hit in fts.query("backups restoring", 5)] == ["a0"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("TAPPING_TERM", '"tapping_term"'),
        ("LCTL_T(KC_ESC)", '"lctl_t(kc_esc)"'),
        ("a AND b", '"a" OR "and" OR "b"'),
        ('say "hi"', '"say" OR """hi"""'),
        ("col:value foo* ^start", '"col:value" OR "foo*" OR "^start"'),
        ("Femke femke", '"femke"'),
        ("- -> ?? __", ""),
        ("", ""),
    ],
)
def test_build_match_query_quotes_every_term(text: str, expected: str) -> None:
    assert build_match_query(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        'unbalanced "quote',
        "NEAR(a b)",
        "a OR OR b",
        "NOT",
        "text: column filter",
        "{text}: x",
        "prefix*",
        "^",
        "(((",
        "KeyError: 'sku_id'",
        "--keep-monthly 12",
    ],
)
def test_fts_syntax_in_user_text_never_breaks_the_query(
    fts: FtsIndex, text: str
) -> None:
    fts.upsert(["a0"], ["plain chunk text"], [_meta("a.md")])
    fts.query(text, 5)  # must not raise sqlite3.OperationalError


@pytest.mark.parametrize(
    ("query", "document"),
    [
        ("LCTL_T(KC_ESC)", "Caps becomes `LCTL_T(KC_ESC)` on the caps key"),
        ("127.0.0.11", "the embedded DNS server at 127.0.0.11 resolves names"),
        ("KeyError: 'sku_id'", "the loader raised `KeyError: 'sku_id'` again"),
        ("--keep-monthly 12", "prune with --keep-daily 7 --keep-monthly 12"),
    ],
)
def test_exact_identifiers_are_found(fts: FtsIndex, query: str, document: str) -> None:
    fts.upsert(
        ["hit", "other"],
        [document, "unrelated text about sourdough"],
        [_meta("a.md"), _meta("b.md")],
    )
    assert fts.query(query, 5)[0][0] == "hit"


def test_query_without_searchable_terms_returns_nothing(fts: FtsIndex) -> None:
    fts.upsert(["a0"], ["text"], [_meta("a.md")])
    assert fts.query("-- ->", 5) == []


def test_missing_fts5_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate a SQLite without FTS5: creating the probe table fails the
    # same way ("no such module").
    monkeypatch.setattr(
        fts_module,
        "_FTS5_PROBE_SQL",
        "CREATE VIRTUAL TABLE temp.fts5_probe USING no_such_fts(text)",
    )
    with pytest.raises(FtsUnavailableError, match="FTS5"):
        require_fts5()


def test_changed_tokenizer_drops_the_old_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_dir = tmp_path / "db"
    FtsIndex(db_dir, "notes").upsert(["a0"], ["text"], [_meta("a.md")])

    old_tokenizer = fts_module.FTS_TOKENIZER
    new_tokenizer = "unicode61"
    monkeypatch.setattr(fts_module, "FTS_TOKENIZER", new_tokenizer)
    monkeypatch.setattr(
        fts_module,
        "_SCHEMA",
        fts_module._SCHEMA.replace(
            f"tokenize='{old_tokenizer}'", f"tokenize='{new_tokenizer}'"
        ),
    )
    reopened = FtsIndex(db_dir, "notes")
    assert reopened.count() == 0  # refilled from Chroma by the next index run

    conn = sqlite3.connect(db_dir / "keyword.sqlite3")
    (sql,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'"
    ).fetchone()
    conn.close()
    assert f"tokenize='{new_tokenizer}'" in sql
