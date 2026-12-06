import hashlib
from pathlib import Path

from app.models.knowledge import KnowledgeChunk, KnowledgeIndexState
from app.services.rag.chunker import (
    compute_kb_hash,
    load_and_chunk_knowledge_base,
    parse_frontmatter,
    resolve_kb_dir,
)
from app.services.rag.indexer import sync_knowledge_base
from app.services.rag.retriever import normalize_arabic, retrieve_knowledge


class FakeEmbeddings:
    """Deterministic lightweight embeddings based on normalized character trigrams."""

    def __init__(self, dims: int = 32):
        self.dims = dims

    def _embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        norm = normalize_arabic(text)
        for token in norm.split():
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = digest[0] % self.dims
            vec[idx] += 1.0
        length = sum(v * v for v in vec) ** 0.5
        return [v / length for v in vec] if length > 0 else vec

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


def test_parse_frontmatter_and_chunk_real_kb():
    meta, body = parse_frontmatter("---\ntitle: \"اختبار\"\ncategory: \"faq\"\n---\n\n## قسم\nمحتوى")
    assert meta["title"] == "اختبار"
    assert meta["category"] == "faq"
    assert "## قسم" in body

    kb_dir = resolve_kb_dir()
    chunks = load_and_chunk_knowledge_base(kb_dir)
    assert len(chunks) > 20
    assert all(c.source_file.lower() != "readme.md" for c in chunks)
    assert any(c.source_file == "accounts_guide.md" for c in chunks)
    assert any(c.source_file == "cards_guide.md" for c in chunks)


def test_sync_knowledge_base_auto_reindex_on_model_change(db_session, tmp_path: Path):
    (tmp_path / "README.md").write_text("# Ignored\n", encoding="utf-8")
    (tmp_path / "accounts.md").write_text(
        "---\ntitle: \"الحسابات\"\ncategory: \"products\"\nservice_type: \"account_opening\"\n---\n\n"
        "## حساب الشباب\nحساب الشباب متاح من سن 15 إلى 21 سنة ببطاقة الرقم القومي فقط.\n",
        encoding="utf-8",
    )
    (tmp_path / "cards.md").write_text(
        "---\ntitle: \"البطاقات\"\ncategory: \"products\"\nservice_type: \"card_issuance\"\n---\n\n"
        "## بطاقة الخصم المباشر\nيشترط وجود حساب بنكي مفعّل أولاً لإصدار بطاقة الخصم المباشر.\n",
        encoding="utf-8",
    )

    fake_emb = FakeEmbeddings(dims=32)
    first = sync_knowledge_base(
        db=db_session,
        embeddings=fake_emb,
        kb_dir=tmp_path,
        embedding_model="qwen3-embedding:0.6b",
    )
    assert first["status"] == "reindexed"
    assert first["chunk_count"] == 2
    assert db_session.query(KnowledgeChunk).count() == 2

    # Second run with identical files and model should skip reindexing
    second = sync_knowledge_base(
        db=db_session,
        embeddings=fake_emb,
        kb_dir=tmp_path,
        embedding_model="qwen3-embedding:0.6b",
    )
    assert second["status"] == "up_to_date"

    # Changing embedding model triggers automatic reindex without code changes
    third = sync_knowledge_base(
        db=db_session,
        embeddings=FakeEmbeddings(dims=64),
        kb_dir=tmp_path,
        embedding_model="qwen3-embedding:4b",
    )
    assert third["status"] == "reindexed"
    assert third["embedding_model"] == "qwen3-embedding:4b"
    state = db_session.query(KnowledgeIndexState).filter(KnowledgeIndexState.id == 1).first()
    assert state is not None
    assert state.embedding_model == "qwen3-embedding:4b"
    assert state.kb_hash == compute_kb_hash(tmp_path)


def test_retrieve_knowledge_and_category_filter(db_session, tmp_path: Path):
    (tmp_path / "cards.md").write_text(
        "---\ntitle: \"دليل البطاقات\"\ncategory: \"products\"\nservice_type: \"card_issuance\"\n---\n\n"
        "## بطاقة الائتمان\nتتطلب بطاقة الائتمان إثبات دخل ومستند ضمان مع فترة سماح 55 يوماً.\n",
        encoding="utf-8",
    )
    (tmp_path / "support.md").write_text(
        "---\ntitle: \"الدعم والأمان\"\ncategory: \"support\"\nservice_type: \"general\"\n---\n\n"
        "## مكافحة الاحتيال\nلا تشارك رمز OTP أو PIN مع أي شخص.\n",
        encoding="utf-8",
    )

    fake_emb = FakeEmbeddings()
    sync_knowledge_base(
        db=db_session,
        embeddings=fake_emb,
        kb_dir=tmp_path,
        embedding_model="qwen3-embedding:0.6b",
    )

    results = retrieve_knowledge(
        db=db_session,
        query="فترة السماح لبطاقة الائتمان",
        category="products",
        top_k=3,
        embeddings=fake_emb,
    )
    assert len(results) == 1
    assert results[0]["source_file"] == "cards.md"
    assert "55 يوماً" in results[0]["content"]
