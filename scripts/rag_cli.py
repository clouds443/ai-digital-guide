"""Prepare and evaluate the RAG pipeline without starting application services."""

import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from evaluate_lingshan_qa import DEFAULT_DATASET, _keyword_matches, load_backend_env, load_cases
from knowledge_base import get_knowledge_base
from rag_service import RAGService
from rag_vector import (
    CONTEXT_LIMIT, EMBEDDING_MODEL, RECALL_LIMIT, RERANKER_MODEL,
    VectorRetriever, index_directory, model_directory,
)
from runtime_paths import seed_runtime_tree


DEFAULT_CASES = ROOT / "tests" / "fixtures" / "lingshan_retrieval_25.jsonl"
ARTIFACTS = {
    "embedding": (
        "Qdrant/bge-small-zh-v1.5", "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        {"model_optimized.onnx": 94781076, "tokenizer.json": 439125,
         "config.json": 739, "tokenizer_config.json": 367, "special_tokens_map.json": 125},
    ),
    "reranker": (
        "onnx-community/bge-reranker-v2-m3-ONNX", "6f5ff65298512715a1e669753bc754d2bc8f367b",
        {"onnx/model_int8.onnx": 570727094, "tokenizer.json": 17082900,
         "config.json": 848, "tokenizer_config.json": 1203, "special_tokens_map.json": 964},
    ),
}


def prepare_models():
    for directory, (repo, revision, files) in ARTIFACTS.items():
        for filename, size in files.items():
            path = model_directory() / directory / filename
            if path.is_file() and path.stat().st_size == size:
                continue
            print(f"正在下载 {repo}/{filename} ({size:,} bytes)", file=sys.stderr, flush=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".download")
            try:
                with requests.get(
                    f"https://huggingface.co/{repo}/resolve/{revision}/{filename}",
                    stream=True, timeout=(15, 120),
                ) as response:
                    response.raise_for_status()
                    with temporary.open("wb") as output:
                        for chunk in response.iter_content(1024 * 1024):
                            output.write(chunk)
                if temporary.stat().st_size != size:
                    raise ValueError(f"模型文件大小不匹配：{filename}")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


def evidence_rank(items, case):
    for rank, item in enumerate(items, start=1):
        if item.get("document_id") == case["source_doc"] and all(
            _keyword_matches(item["content"], phrase) for phrase in case["evidence"]
        ):
            return rank
    return None


def summary(rows, method):
    ranks = [row["ranks"][method] for row in rows if row["covered"]]
    times = sorted(row["latency_ms"][method] for row in rows)
    return {
        "hit_at_10": (
            round(sum(rank is not None for rank in ranks) / len(ranks), 4)
            if method != "reranked" else None
        ),
        "hit_at_3": round(sum(rank is not None and rank <= 3 for rank in ranks) / len(ranks), 4),
        "mrr_at_3": round(sum(1 / rank for rank in ranks if rank is not None and rank <= 3) / len(ranks), 4),
        "p50_ms": round(median(times), 2),
        "p95_ms": round(times[math.ceil(0.95 * len(times)) - 1], 2),
    }


def reference_coverage(kb):
    reference_texts = {}
    for chunk in kb.chunks:
        reference_texts.setdefault(chunk["document_id"], []).append(chunk["content"])
    references = {key: "\n".join(text) for key, text in reference_texts.items()}
    items = []
    for case in load_cases(DEFAULT_DATASET):
        source = case["source_doc"]
        text = references.get(source, "")
        missing = [
            phrase for phrase in case.get("must_include", []) if not _keyword_matches(text, phrase)
        ]
        if source == "系统配置":
            status = "system_configuration"
        elif not text:
            status = "reference_missing"
        else:
            status = "partial_keyword_match" if missing else "all_keywords_found"
        items.append({"id": case["id"], "source_doc": source, "status": status, "missing_keywords": missing})
    return {"counts": dict(Counter(item["status"] for item in items)), "items": items}


def evaluate(kb, retriever, dataset):
    cases = load_cases(dataset)
    if not cases or not any(case["source_doc"] and case["evidence"] for case in cases):
        raise ValueError("评测集需要有已标注原始资料和证据的题目")
    passages = kb.semantic_passages()
    invalid = [
        case["id"] for case in cases if case["source_doc"] and
        (not case["evidence"] or not evidence_rank(passages, case))
    ]
    if invalid:
        raise ValueError("下列题目的标注证据无法在同一切片核对：" + ", ".join(invalid))
    # Exclude model load and initial indexing from warm query latency.
    warmup = retriever.search(kb, "灵山胜境在哪里？")
    if warmup.mode != "vector_reranked":
        raise RuntimeError(f"评测需要真实召回和重排，预热返回了 {warmup.mode}")

    rows = []
    for case in cases:
        question = case["question"]
        started = perf_counter()
        keyword = kb.search(question, n_results=RECALL_LIMIT)
        keyword_ms = (perf_counter() - started) * 1000
        result = retriever.search(kb, question)
        if result.mode != "vector_reranked":
            raise RuntimeError(f"{case['id']} 未走完整的向量召回和重排：{result.mode}")
        vector_ms = result.timings_ms["sync"] + result.timings_ms["recall"]
        ranked = {"keyword": keyword, "vector": result.candidates, "reranked": result.selected}
        row = {
            **case, "covered": bool(case["source_doc"]),
            "ranks": {method: evidence_rank(items, case) if case["source_doc"] else None
                      for method, items in ranked.items()},
            "latency_ms": {"keyword": keyword_ms, "vector": vector_ms,
                           "reranked": vector_ms + result.timings_ms["rerank"]},
            "top3": {method: items[:CONTEXT_LIMIT] for method, items in ranked.items()},
        }
        rows.append(row)

    return {
        "docs_dir": str(kb.docs_dir),
        "indexed_passages": len(passages),
        "passages_by_document": dict(Counter(p["document_id"] for p in passages)),
        "embedding": EMBEDDING_MODEL, "reranker": RERANKER_MODEL,
        "covered_count": sum(row["covered"] for row in rows),
        "uncovered_count": sum(not row["covered"] for row in rows),
        "metrics": {method: summary(rows, method) for method in ("keyword", "vector", "reranked")},
        "reference_coverage_100": reference_coverage(kb),
        "items": rows,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="Explicitly download the two pinned RAG models and prepare Qdrant")
    query = commands.add_parser("query", help="Show recalled and reranked passages")
    query.add_argument("question")
    query.add_argument("--answer", action="store_true", help="Also run the application's answer path")
    benchmark = commands.add_parser("evaluate", help="Compare keyword search, vector recall and reranking")
    benchmark.add_argument("--dataset", type=Path, default=DEFAULT_CASES)
    benchmark.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    load_backend_env()
    seed_runtime_tree("knowledge")
    kb = get_knowledge_base()
    retriever = VectorRetriever(index_directory())
    try:
        if args.command == "prepare":
            prepare_models()
            index = retriever.sync(kb)
            demo = retriever.search(kb, "灵山胜境在哪里？")
            if demo.mode != "vector_reranked":
                raise RuntimeError(f"模型准备失败，试跑返回 {demo.mode}")
            payload = {"docs_dir": str(kb.docs_dir), "index": index, "retrieval_mode": demo.mode}
        elif args.command == "query":
            result = retriever.search(kb, args.question)
            payload = {
                "question": args.question, "retrieval_mode": result.mode, "timings_ms": result.timings_ms,
                "candidates": result.candidates, "selected": result.selected,
            }
            if args.answer:
                payload["answer"] = RAGService(retriever=retriever).chat_detail(args.question)
        else:
            payload = evaluate(kb, retriever, args.dataset)
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                payload = {key: payload[key] for key in ("indexed_passages", "covered_count", "uncovered_count", "metrics")}
                payload["output"] = str(args.output)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except (OSError, RuntimeError, ValueError, requests.RequestException) as exc:
        print(f"RAG 操作失败：{exc}", file=sys.stderr)
        return 1
    finally:
        retriever.close()


if __name__ == "__main__":
    raise SystemExit(main())
