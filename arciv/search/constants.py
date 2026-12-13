"""Constants for the search engine.

The data home (model files and vector index) is resolved by ``arciv.settings``
so search shares the archive's data directory; see ``SEARCH_HOME`` there.
"""

from enum import StrEnum
from pathlib import Path

from arciv.settings import SEARCH_HOME

QUERY_PREFIX: str = "Represent this sentence for searching relevant passages: "

MODEL_ID: str = "MongoDB/mdbr-leaf-ir"

MODEL_DIR: Path = SEARCH_HOME / "model"
TOKENIZER_FILENAME: str = "tokenizer.json"
ONNX_FILENAME: str = "onnx/model.onnx"
ONNX_DATA_FILENAME: str = "onnx/model.onnx_data"

DEFAULT_DB_DIR: Path = SEARCH_HOME / "db"

# The embedder counts real model tokens; the chunker counts characters
# (chonkie's default "character" tokenizer). Roughly 4 characters per token,
# so 1200-char chunks plus breadcrumb and overlap sit well inside the
# 512-token model limit.
MAX_TOKENS: int = 512
CHUNK_TARGET_CHARS: int = 1200
CHUNK_OVERLAP_CHARS: int = 200
BATCH_SIZE: int = 8
EMBEDDING_DIM: int = 768

# Each indexed root gets its own Chroma collection; this one is used when
# no --collection is given, so single-source setups never see the concept.
DEFAULT_COLLECTION: str = "microrag"
VECTOR_SPACE: dict[str, str] = {"hnsw:space": "cosine"}

# Keyword (BM25) index: one SQLite FTS5 file next to Chroma's files in the DB
# dir, shared by all collections. Porter stemming over unicode61: without it,
# hybrid ranked worse than vector-only on the paraphrase evals (plural and
# verb forms such as backups/backup never matched). Porter is English-only;
# on Dutch it mostly merges real inflections (oude/oud, gebruikte/gebruikt)
# but also some unrelated words (kans/kan, zes/ze, mens/men), which only
# weakens those words on the keyword side. Changing this rebuilds the keyword
# index from Chroma on the next index/refresh.
FTS_FILENAME: str = "keyword.sqlite3"
FTS_TOKENIZER: str = "porter unicode61 remove_diacritics 2"

# Hybrid retrieval: each retriever contributes its top CANDIDATE_DEPTH chunks,
# fused with reciprocal rank fusion (score = sum of 1 / (RRF_K + rank)).
# k=60 is the value from the original RRF paper and needs no tuning per corpus.
CANDIDATE_DEPTH: int = 50
RRF_K: int = 60

# Cross-encoder reranker over the top of retrieve()'s list. The notes are
# English with the odd Dutch word; gte-multilingual ranked English best of the
# models that fit the latency budget, and handles the Dutch words too. The
# int8 export is about 4x faster on CPU than fp32. onnx-community is a
# conversion repo, not the model author's, so the download is pinned to the
# commit that was evaluated. Each model gets its own folder under MODEL_DIR
# (the embedder predates this and sits at its root).
RERANK_MODEL_ID: str = "onnx-community/gte-multilingual-reranker-base"
RERANK_MODEL_REVISION: str = "ee64367e35a2db0da46bb6497e13a18f8bd585cb"
RERANK_MODEL_DIR: Path = MODEL_DIR / "gte-multilingual-reranker-base"
RERANK_ONNX_FILENAME: str = "onnx/model_int8.onnx"
# Rerank depth, measured at 10/20/30/50: the committed query sets reach MRR
# 1.0 from depth 10 on, and on a harder English probe depth 10 ranked best
# (MRR 0.83 against 0.79 at 20 and 30): deeper candidates only added
# distractors. Scoring time grows linearly with depth.
RERANK_DEPTH: int = 10
RERANK_MAX_TOKENS: int = 512


class SearchMode(StrEnum):
    """Which retrievers `arciv search query` runs."""

    HYBRID = "hybrid"
    VECTOR = "vector"
    KEYWORD = "keyword"
