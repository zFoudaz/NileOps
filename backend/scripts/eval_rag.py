"""Evaluation runner for NileOps Agentic RAG using backend/knowledge_base/eval_questions.json."""

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402, F401
from app.api.deps import get_password_hash  # noqa: E402
from app.database import Base, SessionLocal  # noqa: E402
from app.models.enums import RequestStatus, RequestType, UserRole  # noqa: E402
from app.models.request import Request  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.agent.runner import run_customer_agent  # noqa: E402
from app.services.rag.chunker import resolve_kb_dir  # noqa: E402
from app.services.rag.indexer import sync_knowledge_base  # noqa: E402
from app.services.rag.retriever import retrieve_knowledge  # noqa: E402


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return SessionCls()


def run_retrieval_eval(db, questions: list[dict]) -> None:
    rag_cases = [q for q in questions if q.get("category") == "rag_policy"]
    hits = 0
    for case in rag_cases:
        results = retrieve_knowledge(db=db, query=case["question"], top_k=5)
        retrieved_sources = {r["source_file"] for r in results}
        expected = set(case.get("expected_sources", []))
        matched = bool(retrieved_sources & expected)
        if matched:
            hits += 1
        print(
            f"[{'PASS' if matched else 'MISS'}] {case['id']} | expected={sorted(expected)} | got={sorted(retrieved_sources)}"
        )
    print(f"\nRetrieval Source Hit Rate: {hits}/{len(rag_cases)} ({(hits / max(len(rag_cases), 1)) * 100:.1f}%)")


def run_full_agent_eval(db, questions: list[dict]) -> None:
    demo_user = db.query(User).filter(User.email == "eval_customer@nileops.test").first()
    if not demo_user:
        demo_user = User(
            name="عميل التقييم",
            email="eval_customer@nileops.test",
            password_hash=get_password_hash("EvalPass123!"),
            role=UserRole.CUSTOMER,
        )
        db.add(demo_user)
        db.flush()
        db.add(
            Request(
                customer_id=demo_user.id,
                request_type=RequestType.ACCOUNT_OPENING,
                sub_type="individual",
                status=RequestStatus.PENDING_CORRECTION,
            )
        )
        db.commit()
        db.refresh(demo_user)

    for case in questions:
        reply = run_customer_agent(
            db=db,
            current_user=demo_user,
            user_message=case["question"],
        )
        print(
            f"{case['id']} ({case['expected_route']}) | tools={reply.tools_used} | sources={reply.sources}"
        )
        print(f"  Q: {case['question']}")
        print(f"  A: {reply.content[:220]}...\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate NileOps Agentic RAG pipeline.")
    parser.add_argument("--retrieval-only", action="store_true", help="Run pgvector/RAG retrieval evaluation only.")
    parser.add_argument("--in-memory", action="store_true", help="Use temporary in-memory SQLite DB instead of DATABASE_URL.")
    args = parser.parse_args()

    eval_path = resolve_kb_dir() / "eval_questions.json"
    eval_data = json.loads(eval_path.read_text(encoding="utf-8"))
    questions = eval_data["questions"]

    db = _make_memory_session() if args.in_memory else SessionLocal()
    try:
        sync_info = sync_knowledge_base(db=db)
        print("Knowledge Base Sync:", sync_info)
        if args.retrieval_only:
            run_retrieval_eval(db, questions)
        else:
            run_full_agent_eval(db, questions)
    finally:
        db.close()


if __name__ == "__main__":
    main()
