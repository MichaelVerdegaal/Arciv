"""ONNX cross-encoder that scores (query, passage) pairs for reranking."""

from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from .constants import RERANK_MAX_TOKENS


class Reranker:
    """Score how well passages answer a query with a local ONNX cross-encoder.

    The model reads the query and one passage together (query first, as the
    rerankers were trained) and outputs a single relevance logit per pair.
    Scores are that logit through a sigmoid: a 0-1 relevance where higher is
    better. Uses CPU only.

    Each pair runs on its own, never batched. The int8 model quantizes
    activations with one scale per run, so in a batch a pair's score shifts
    with its batch-mates and their padding (by up to 0.05 in testing). Single
    pairs measured as fast as batches of 4 on CPU, and need no padding.
    """

    def __init__(self, model_path: Path, tokenizer_path: Path) -> None:
        """Load the tokenizer and the ONNX session.

        Args:
            model_path: Path to the ONNX model file.
            tokenizer_path: Path to the tokenizer.json file.

        Raises:
            FileNotFoundError: If either file is missing.
            ValueError: If the model has no ``logits`` output.
        """
        if not model_path.exists():
            raise FileNotFoundError(f"Reranker ONNX model not found: {model_path}")
        if not tokenizer_path.exists():
            raise FileNotFoundError(f"Reranker tokenizer not found: {tokenizer_path}")
        self._model_path = model_path

        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        # Longest-first cuts the passage, and only cuts into the query when the
        # query alone is near the limit (long stdin queries).
        self._tokenizer.enable_truncation(RERANK_MAX_TOKENS, strategy="longest_first")
        # The exported tokenizer.json pads every input to 512 tokens, which
        # makes a short pair cost as much as a long one.
        self._tokenizer.no_padding()

        self._session = ort.InferenceSession(
            str(model_path),
            providers=["CPUExecutionProvider"],
        )
        self._input_names = {inp.name for inp in self._session.get_inputs()}
        output_names = [out.name for out in self._session.get_outputs()]
        if "logits" not in output_names:
            raise ValueError(
                f"Reranker model {model_path} has outputs {output_names}, "
                "expected 'logits'."
            )

    def score(self, query: str, passages: list[str]) -> np.ndarray:
        """Score each passage against the query.

        Args:
            query: The search query.
            passages: Passage texts, in any order.

        Returns:
            Array of shape (len(passages),) with 0-1 relevance scores, in the
            order of ``passages``.
        """
        logits = np.array([self._logit(query, p) for p in passages], dtype=np.float32)
        return 1.0 / (1.0 + np.exp(-logits))

    def _logit(self, query: str, passage: str) -> float:
        """Return the raw relevance logit of one (query, passage) pair."""
        encoded = self._tokenizer.encode(query, passage)
        input_feed = {
            "input_ids": np.array([encoded.ids], dtype=np.int64),
            "attention_mask": np.array([encoded.attention_mask], dtype=np.int64),
            "token_type_ids": np.array([encoded.type_ids], dtype=np.int64),
        }
        input_feed = {k: v for k, v in input_feed.items() if k in self._input_names}
        return float(self._session.run(["logits"], input_feed)[0][0, 0])

    def __repr__(self) -> str:
        """Representation of the Reranker instance."""
        return f"Reranker(model_path={self._model_path})"
