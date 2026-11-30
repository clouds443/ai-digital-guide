import io
from importlib.util import find_spec
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import knowledge_base
from knowledge_base import KnowledgeBase
from rag_service import RAGService


def sample_docx():
    doc = Document()
    table = doc.add_table(rows=1, cols=4)
    for cell, value in zip(table.rows[0].cells, ("景点ID", "景点名称", "详细介绍", "开放信息")):
        cell.text = value
    for row in (
        ("LS-01", "松风台", "适合拍照。" * 110, "8:00"),
        ("LS-02", "听泉亭", "可观太湖风光。", "10:00"),
    ):
        for cell, value in zip(table.add_row().cells, row):
            cell.text = value
    stream = io.BytesIO()
    doc.save(stream)
    return stream.getvalue()


class VectorRagTests(unittest.TestCase):
    def setUp(self):
        runtime = tempfile.TemporaryDirectory()
        self.addCleanup(runtime.cleanup)
        self.path = Path(runtime.name)
        self.kb = KnowledgeBase(self.path)
        self.enterContext(patch.object(knowledge_base, "DATA_DIR", str(self.path)))
        self.enterContext(patch.object(knowledge_base, "ADMIN_DOCS_FILE", str(self.path / "admin.json")))
        self.enterContext(patch.object(knowledge_base, "_kb", self.kb))

    def test_configured_directory_is_used_at_construction(self):
        with patch.dict(os.environ, {"RAG_DOCS_DIR": str(self.path)}):
            self.assertEqual(Path(KnowledgeBase().docs_dir), self.path)

    def test_explicit_missing_directory_cannot_publish_empty_semantic_snapshot(self):
        with self.assertRaises(FileNotFoundError):
            KnowledgeBase(self.path / "missing").semantic_snapshot()

    def test_structured_scenic_rows_keep_each_field_with_its_scenic(self):
        (self.path / "景点.docx").write_bytes(sample_docx())
        passages = self.kb.semantic_passages()
        first = [p["content"] for p in passages if "松风台" in p["content"]]
        second = [p["content"] for p in passages if "听泉亭" in p["content"]]
        self.assertGreater(len(first), 1)
        self.assertTrue(all("LS-01" in chunk and "听泉亭" not in chunk for chunk in first))
        self.assertTrue(any("开放信息：8:00" in chunk for chunk in first))
        self.assertTrue(any("开放信息：10:00" in chunk and "LS-02" in chunk for chunk in second))
        self.assertTrue(all(len(p["content"]) <= 320 for p in passages))

    def test_another_knowledge_base_observes_admin_updates(self):
        peer = KnowledgeBase(self.path)
        self.assertEqual(peer.semantic_passages(), ())
        doc = knowledge_base.add_admin_document("新资料", "新增展厅近太湖。")
        self.assertEqual([p["document_id"] for p in peer.semantic_passages()], [doc["id"]])
        knowledge_base.delete_admin_document(doc["id"])
        self.assertEqual(peer.semantic_passages(), ())

    @unittest.skipUnless(find_spec("qdrant_client"), "Install backend/requirements-rag.txt for Qdrant integration")
    def test_persistent_qdrant_reuses_points_and_removes_deleted_passages(self):
        import main
        from rag_vector import VectorRetriever

        def new_retriever():
            embedder = Mock()
            embedder.passage_embed.side_effect = lambda texts, **kwargs: ([1.0] + [0.0] * 511 for _ in texts)
            embedder.query_embed.return_value = iter([[1.0] + [0.0] * 511])
            reranker = Mock()
            reranker.rerank.side_effect = lambda query, texts, **kwargs: range(len(texts))
            return VectorRetriever(self.path / "qdrant", embedder=embedder, reranker=reranker), embedder, reranker

        (self.path / "景点.docx").write_bytes(sample_docx())
        upload = Document()
        upload.add_paragraph("湖畔的昆虫展于夜间开放，展厅位于观景平台东侧，入口旁设有展览介绍牌。")
        stream = io.BytesIO()
        upload.save(stream)
        stream.seek(0)
        client = main.app.test_client()
        with patch("auth_service.get_current_user", return_value={"role": "admin"}):
            response = client.post("/api/admin/knowledge/upload", data={"files": (stream, "湖畔.docx")})
        self.assertEqual(response.status_code, 200)
        doc = response.get_json()["created"][0]
        retriever, embedder, _ = new_retriever()
        try:
            first = retriever.search(self.kb, "昆虫展")
            self.assertIn(doc["id"], {p["document_id"] for p in first.candidates})
            self.assertEqual(len(first.selected), 3)
            self.assertEqual(first.selected[0]["id"], first.candidates[-1]["id"])
            self.assertEqual(embedder.passage_embed.call_count, 1)
        finally:
            retriever.close()

        retriever, embedder, reranker = new_retriever()
        try:
            with patch("auth_service.get_current_user", return_value={"role": "admin"}):
                response = client.delete(f"/api/admin/knowledge/{doc['id']}")
            self.assertTrue(response.get_json()["ok"])
            reranker.rerank.side_effect = RuntimeError("reranker unavailable")
            result = retriever.search(self.kb, "昆虫展")
            self.assertNotIn(doc["id"], {p["document_id"] for p in result.candidates})
            embedder.passage_embed.assert_not_called()
            self.assertEqual(result.mode, "vector_only")
            self.assertEqual(result.selected, result.candidates[:3])
        finally:
            retriever.close()

    def test_flask_knowledge_answer_generates_from_selected_passages(self):
        import main
        from rag_vector import RetrievalResult

        selected = [
            {"id": str(n), "source": "说明.docx", "title": "说明", "content": f"证据文本 {n}", "excerpt": f"证据文本 {n}"}
            for n in (3, 2, 1)
        ]
        retriever = Mock()
        unselected = {"id": "4", "source": "说明.docx", "content": "其他候选，不能进入生成上下文"}
        retriever.search.return_value = RetrievalResult([unselected, *selected], selected, "vector_reranked")
        service = RAGService(api_key="test-key-long-enough", retriever=retriever)
        upstream = MagicMock()
        upstream.read.return_value = json.dumps({"choices": [{"message": {"content": "这是有来源的回答。"}}]}).encode()
        upstream.__enter__.return_value = upstream
        with patch.object(main, "rag", service), patch("rag_service.urlopen", return_value=upstream) as request:
            client = main.app.test_client()
            result = client.post("/api/chat", json={"query": "成人门票多少钱？"}).get_json()
            sent = json.loads(request.call_args.args[0].data)["messages"]
            self.assertEqual(result["answer_provider"], "deepseek")
            self.assertEqual(result["retrieval_mode"], "vector_reranked")
            self.assertEqual([s["id"] for s in result["sources"]], ["3", "2", "1"])
            self.assertIn("证据文本 3", sent[-2]["content"])
            self.assertIn("证据文本 1", sent[-2]["content"])
            self.assertNotIn("210", sent[-2]["content"])
            self.assertNotIn(unselected["content"], sent[-2]["content"])
            request.reset_mock()
            retriever.reset_mock()
            hello = client.post("/api/chat", json={"query": "你好"}).get_json()
            self.assertEqual(hello["answer_provider"], "direct_fact")
            retriever.search.assert_not_called()
            request.assert_not_called()

    def test_explicit_abstention_is_preserved_for_uncovered_question(self):
        from rag_service import INSUFFICIENT_ANSWER, NO_EVIDENCE
        from rag_vector import RetrievalResult

        sources = [{"id": "buddha", "source": "介绍.docx", "content": "灵山大佛景点介绍。"}]
        retriever = Mock()
        retriever.search.return_value = RetrievalResult(sources, sources, "vector_reranked")
        service = RAGService(api_key="test-key-long-enough", retriever=retriever)
        question = "灵山大佛附近是否提供婴儿护理室，具体在哪一层？"
        with patch.object(service, "_llm_chat", return_value=NO_EVIDENCE):
            result = service.chat_detail(question)
        self.assertEqual(result["answer"], INSUFFICIENT_ANSWER)
        self.assertEqual(result["sources"], [])
        self.assertEqual(RAGService(api_key="", retriever=retriever).chat_detail(question)["answer"], INSUFFICIENT_ANSWER)

    def test_vector_failure_uses_keyword_evidence_and_missing_key_uses_rules(self):
        retriever = Mock()
        retriever.search.side_effect = RuntimeError("vector index unavailable")
        with patch.object(self.kb, "search", return_value=[]) as search:
            result = RAGService(api_key="", retriever=retriever).chat_detail("成人门票多少钱？")
        search.assert_called_once()
        self.assertEqual(search.call_args.kwargs["n_results"], 3)
        self.assertEqual(result["retrieval_mode"], "keyword_fallback")
        self.assertEqual(result["answer_provider"], "direct_fact")
        self.assertEqual(result["sources"], [])
        self.assertIn("210", result["answer"])
