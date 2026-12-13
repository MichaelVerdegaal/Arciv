"""Tests for the ONNX cross-encoder Reranker.

The model tests need `arciv search download`, like the embedder tests.
"""

from pathlib import Path

import numpy as np
import pytest

from arciv.search.constants import (
    RERANK_MODEL_DIR,
    RERANK_ONNX_FILENAME,
    TOKENIZER_FILENAME,
)
from arciv.search.reranker import Reranker

MODEL_PATH = RERANK_MODEL_DIR / RERANK_ONNX_FILENAME
TOKENIZER_PATH = RERANK_MODEL_DIR / TOKENIZER_FILENAME

needs_model = pytest.mark.skipif(
    not (MODEL_PATH.exists() and TOKENIZER_PATH.exists()),
    reason=f"Reranker model not found at {RERANK_MODEL_DIR}; run 'arciv search download' first.",
)


@pytest.fixture(scope="module")
def reranker() -> Reranker:
    return Reranker(model_path=MODEL_PATH, tokenizer_path=TOKENIZER_PATH)


def test_missing_files_raise(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Reranker ONNX model"):
        Reranker(tmp_path / "model.onnx", tmp_path / "tokenizer.json")


@needs_model
def test_scores_are_one_probability_per_passage(reranker: Reranker) -> None:
    scores = reranker.score("espresso grind size", ["a", "b", "c"])
    assert scores.shape == (3,)
    assert np.all((scores >= 0.0) & (scores <= 1.0))


@needs_model
def test_empty_passages(reranker: Reranker) -> None:
    assert reranker.score("anything", []).shape == (0,)


@needs_model
def test_relevant_passage_outscores_unrelated_one(reranker: Reranker) -> None:
    relevant = "Grind finer when the espresso tastes sour and runs too fast."
    unrelated = "Restic prunes old snapshots with --keep-monthly 12."
    scores = reranker.score("my espresso tastes sour", [unrelated, relevant])
    assert scores[1] > scores[0]


@needs_model
def test_dutch_query_and_passage(reranker: Reranker) -> None:
    relevant = (
        "Voorlopige aanslag aangevraagd bij de Belastingdienst, zodat de "
        "inkomstenbelasting per maand wordt betaald."
    )
    unrelated = "De zuurdesem moet een nacht in de koelkast rijzen."
    scores = reranker.score(
        "inkomstenbelasting maandelijks betalen", [unrelated, relevant]
    )
    assert scores[1] > scores[0]


@needs_model
def test_score_does_not_depend_on_batch_or_position(reranker: Reranker) -> None:
    passages = [
        "short one",
        "a somewhat longer passage about vector search and rerankers",
        "medium length text about espresso",
        "x " * 50,
        "the longest passage of the batch, " * 5,
    ]
    together = reranker.score("vector search", passages)
    alone = np.array([reranker.score("vector search", [p])[0] for p in passages])
    assert np.allclose(together, alone, atol=1e-4)


@needs_model
def test_overlong_passage_is_truncated_not_rejected(reranker: Reranker) -> None:
    scores = reranker.score("anything", ["word " * 2000])
    assert scores.shape == (1,)
