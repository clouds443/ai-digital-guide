"""Local BGE retrieval and reranking with a persistent Qdrant collection."""

import atexit
import logging
import math
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import RLock
from time import perf_counter

from runtime_paths import runtime_path


LOGGER = logging.getLogger(__name__)
EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
RERANKER_MODEL = "BAAI/bge-reranker-v2-m3-int8"
EMBEDDING_DIMENSION = 512
COLLECTION = "lingshan_bge_small_zh_v15_46fbe35"
RECALL_LIMIT = 10
CONTEXT_LIMIT = 3
INDEX_BATCH = 32


def model_directory():
    return Path(os.getenv("RAG_MODELS_DIR") or runtime_path(".cache", "rag", "models"))


def index_directory():
    return Path(os.getenv("RAG_INDEX_DIR") or runtime_path(".cache", "rag", "qdrant"))


@dataclass
class RetrievalResult:
    candidates: list
    selected: list
    mode: str
    timings_ms: dict = field(default_factory=dict)


def _passage_input(passage):
    return f"{passage['title']}\n{passage['content']}"


def _millis(started):
    return (perf_counter() - started) * 1000


class VectorRetriever:
    def __init__(self, path, *, embedder=None, reranker=None):
        self.path = path
        self._client = None
        self._embedder = embedder
        self._reranker = reranker
        self._lock = RLock()
        self._indexed_revision = None
        self._count = 0

    def _embedding_model(self):
        if self._embedder is None:
            from fastembed import TextEmbedding

            path = model_directory() / "embedding"
            if not (path / "model_optimized.onnx").is_file():
                raise FileNotFoundError("Embedding 模型未准备，请运行 scripts/rag_cli.py prepare")
            self._embedder = TextEmbedding(
                EMBEDDING_MODEL, specific_model_path=str(path), local_files_only=True,
                providers=["CPUExecutionProvider"], threads=4,
            )
        return self._embedder

    def _reranking_model(self):
        if self._reranker is None:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            path = model_directory() / "reranker"
            if not (path / "onnx" / "model_int8.onnx").is_file():
                raise FileNotFoundError("Reranker 模型未准备，请运行 scripts/rag_cli.py prepare")
            self._reranker = TextCrossEncoder(
                RERANKER_MODEL, specific_model_path=str(path), local_files_only=True,
                providers=["CPUExecutionProvider"], threads=4,
            )
        return self._reranker

    def _database(self):
        from qdrant_client import QdrantClient, models

        if self._client is None:
            client = QdrantClient(path=str(self.path), force_disable_check_same_thread=True)
            try:
                if not client.collection_exists(COLLECTION):
                    client.create_collection(
                        COLLECTION,
                        vectors_config=models.VectorParams(size=EMBEDDING_DIMENSION, distance=models.Distance.COSINE),
                    )
            except Exception:
                client.close()
                raise
            self._client = client
        return self._client

    def sync(self, kb):
        """Upsert missing points and remove stale points before publishing the new revision."""
        from qdrant_client import models

        with self._lock:
            revision, passages = kb.semantic_snapshot()
            if self._indexed_revision == (kb, revision):
                return {"passages": self._count, "added": 0, "deleted": 0}

            database = self._database()
            existing_ids = set()
            offset = None
            while True:
                page, offset = database.scroll(
                    COLLECTION, limit=256, offset=offset, with_payload=False, with_vectors=False,
                )
                existing_ids.update(point.id for point in page)
                if offset is None:
                    break

            wanted_ids = {passage["id"] for passage in passages}
            missing = [passage for passage in passages if passage["id"] not in existing_ids]
            stale = sorted(existing_ids - wanted_ids)
            for start in range(0, len(missing), INDEX_BATCH):
                batch = missing[start:start + INDEX_BATCH]
                vectors = list(self._embedding_model().passage_embed(
                    [_passage_input(passage) for passage in batch], batch_size=INDEX_BATCH,
                ))
                database.upsert(COLLECTION, [
                    models.PointStruct(id=passage["id"], vector=list(map(float, vector)), payload=passage)
                    for passage, vector in zip(batch, vectors, strict=True)
                ])
            for start in range(0, len(stale), 256):
                database.delete(COLLECTION, models.PointIdsList(points=stale[start:start + 256]))

            self._indexed_revision = (kb, revision)
            self._count = len(passages)
            return {"passages": self._count, "added": len(missing), "deleted": len(stale)}

    def search(self, kb, query):
        with self._lock:
            started = perf_counter()
            index = self.sync(kb)
            sync_time = _millis(started)
            if not index["passages"] or not query.strip():
                return RetrievalResult([], [], "vector_empty", {"sync": sync_time})

            started = perf_counter()
            vector = next(iter(self._embedding_model().query_embed(query)))
            result = self._database().query_points(
                COLLECTION, query=list(map(float, vector)), limit=RECALL_LIMIT, with_payload=True,
            )
            candidates = [{**point.payload, "score": round(point.score, 6)} for point in result.points]
            timings = {"sync": sync_time, "recall": _millis(started)}
            if not candidates:
                return RetrievalResult([], [], "vector_empty", timings)

            started = perf_counter()
            try:
                scores = list(map(float, self._reranking_model().rerank(
                    query, [_passage_input(p) for p in candidates], batch_size=RECALL_LIMIT,
                )))
                if len(scores) != len(candidates) or not all(map(math.isfinite, scores)):
                    raise ValueError("Reranker 返回的分数无效")
            except Exception as exc:
                LOGGER.warning("RAG 重排失败，采用向量排序 (%s): %s", type(exc).__name__, exc)
                timings["rerank"] = _millis(started)
                return RetrievalResult(candidates, candidates[:CONTEXT_LIMIT], "vector_only", timings)

            order = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
            selected = [
                {**candidates[position], "rerank_score": round(scores[position], 6)}
                for position in order[:CONTEXT_LIMIT]
            ]
            timings["rerank"] = _millis(started)
            return RetrievalResult(candidates, selected, "vector_reranked", timings)

    def close(self):
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None
                self._indexed_revision = None


@lru_cache(maxsize=None)
def shared_retriever(path):
    retriever = VectorRetriever(path)
    atexit.register(retriever.close)
    return retriever
