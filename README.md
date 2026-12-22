<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/nileops-logo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/nileops-logo-light.svg" />
    <img alt="NileOps" src="docs/brand/nileops-logo-light.svg" width="320" />
  </picture>

  <p><strong>Documents read by AI. Decisions owned by humans.</strong></p>

  <p>
    <a href="https://nile-ops-three.vercel.app"><img alt="Live Demo" src="https://img.shields.io/badge/Live_Demo-nile--ops--three.vercel.app-0e4f4c?style=flat-square&logo=vercel&logoColor=white" /></a>
    <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-0.115-0e4f4c?style=flat-square&logo=fastapi&logoColor=white" />
    <img alt="React" src="https://img.shields.io/badge/React-19-14302f?style=flat-square&logo=react&logoColor=e6c06a" />
    <img alt="PostgreSQL + pgvector" src="https://img.shields.io/badge/PostgreSQL-pgvector-0e4f4c?style=flat-square&logo=postgresql&logoColor=white" />
    <img alt="Temporal" src="https://img.shields.io/badge/Temporal-Workflows-14302f?style=flat-square&logo=temporal&logoColor=white" />
    <img alt="Redis" src="https://img.shields.io/badge/Redis-Locking-0e4f4c?style=flat-square&logo=redis&logoColor=white" />
  </p>

  <p>
    <a href="#overview">Overview</a> ·
    <a href="#demo">Demo</a> ·
    <a href="#workflows--features">Features</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="#quick-start">Quick Start</a>
  </p>
</div>

---

## Overview

Opening a bank account, issuing a credit card, or updating KYC in Egypt still means staff manually re-typing Arabic IDs and eyeballing salary letters. **NileOps** turns that paper queue into a guided digital pipeline where customers submit documents once, bank officers review pre-verified evidence instead of raw paper, and every final decision stays 100% human-owned.

- **Customer Portal:** Upload documents, track live OCR progress, fix extracted typos with an immutable audit trail (`expiry_date` stays locked), and chat with an Arabic/English policy and request-status assistant.
- **Bank Officer Workbench:** Review side-by-side images, cross-validation flags, and employee-only AI document verification verdicts inside a conflict-free, locked review queue.

---

## Demo

- **Live App:** [nile-ops-three.vercel.app](https://nile-ops-three.vercel.app)

<!-- Add walkthrough video thumbnail + link here once recorded:
[![NileOps Demo Video](docs/brand/demo-thumbnail.png)](https://your-video-link-here)
-->

---

## Workflows & Features

### Supported Banking Workflows (3 Request Types, 9 Sub-Types)

| Request Type | Sub-Types | Temporal OCR Documents | VLM Agent-Verified Documents |
|---|---|---|---|
| **Account Opening** | `individual` (21+), `youth` (15-21), `minor` (<15) | National ID / Guardian ID, Proof of Residence, Birth Certificate | `proof_of_income` (individual) |
| **Card Issuance** | `prepaid`, `debit`*, `credit` | National ID, Proof of Residence | `proof_of_income`, `guarantee_proof` (credit) |
| **KYC Update** | `id_renewal`*, `address_update`*, `full_kyc`* | National ID, Proof of Residence | `proof_of_income` (full KYC) |

*\*Requires an active bank account.*

### Key Features

- **Durable 2-Stage Vision OCR (Temporal):** Separates raw vision extraction from structured JSON parsing inside `OcrProcessingWorkflow`, commits per document, exposes live status polling, and retries cleanly without re-running Stage 1. See [TEMPORAL_README.md](TEMPORAL_README.md).
- **14-Digit Egyptian National ID Validation:** Decodes DOB, gender, and governorate directly from the ID number, checks expiry, age rules, and cross-document consistency, and records customer corrections alongside original OCR values.
- **Employee-Only VLM Verification Agent:** Audits `proof_of_income` and `guarantee_proof` across image forensics (EXIF, dimensions, blur), freshness windows, salary math and written-out Arabic amounts (*التفقيط*), and identity matching. Mandatory tool-coverage and fail-safe guardrails back every verdict, generating a short Arabic summary plus a manual check list while keeping results completely hidden from customers.
- **Customer Agentic RAG Assistant:** Answers Arabic/English questions about bank policies, fees, SLAs, active accounts, and live request statuses using `pgvector` and customer-scoped LangChain tools.
- **Conflict-Free Review & Secure Storage:** Uses Redis review locks and decision mutexes to prevent duplicate officer actions, blocks premature decisions (`409 Conflict`) while AI verification runs, stores uploads in S3-compatible storage behind an authenticated proxy, and lets you swap local Ollama or OpenAI-compatible models per role.

---

## Architecture

```mermaid
flowchart TB
    UI["React 19 RTL Client (Customer & Officer)"] --> API["FastAPI Backend (JWT Auth & File Proxy)"]
    API --> PG[("PostgreSQL 16 + pgvector")]
    API --> RD[("Redis 7 (Locks & Mutex)")]
    API --> S3[("S3 Storage (RustFS / IDrive e2)")]
    API --> TS["Temporal Server"]
    TS --> TW["Temporal OCR Worker"]
    API --> VA["VLM Verification Agent"]
    API --> RAG["Agentic RAG Assistant"]
    TW & VA & RAG --> LLM["Per-Role LLM / VLM / Embeddings (Ollama or OpenAI-compatible)"]
    TW & VA --> S3
    TW & VA & RAG --> PG
```

---

## Tech Stack

| Layer | Technologies |
|---|---|
| **Frontend** | React 19, TypeScript, Vite, Tailwind CSS 4, `IBM Plex Sans Arabic` |
| **Backend** | Python 3.12, FastAPI, SQLAlchemy 2.0, Alembic, JWT Auth, Pillow |
| **Workflows & Locking** | Temporal (`temporalio` SDK), Redis 7 |
| **AI & RAG** | LangChain, `pgvector`, pluggable Ollama (`qwen3.5:4b`, `qwen3-embedding:0.6b`) or OpenAI-compatible APIs |
| **Data & Storage** | PostgreSQL 16, S3-compatible storage (`boto3` / RustFS / IDrive e2), Docker Compose |

---

## Quick Start

Requires **Docker & Docker Compose**, plus local **Ollama** (or OpenAI-compatible API keys in `.env`).

```bash
git clone https://github.com/zFoudaz/NileOps.git
cd NileOps
cp .env.example .env            # PowerShell: Copy-Item .env.example .env
ollama pull qwen3.5:4b && ollama pull qwen3-embedding:0.6b   # skip if using cloud APIs
docker compose up --build -d
```

On startup, the backend automatically applies Alembic migrations, seeds the default officer account, initializes the S3 bucket, and indexes `backend/knowledge_base/` into `pgvector`.

| Service | URL |
|---|---|
| **Web App** | http://localhost:5173 |
| **API Docs (Swagger)** | http://localhost:8000/docs |
| **Temporal Web UI** | http://localhost:8233 |
| **RustFS S3 Console** | http://localhost:9001 (`rustfsadmin` / `rustfsadmin`) |

- **Customer account:** Self-register at http://localhost:5173/register.
- **Default bank officer:** `employee@nileops.com` / `EmployeePass123!`.
- **Sample files:** Upload the synthetic Egyptian documents in `sample_documents/` to try the full flow right away.
- **Custom models:** Configure `OCR_*`, `PARSER_*`, `CHAT_*`, `VERIFIER_*`, and `EMBEDDING_*` independently in `.env` (see `.env.example`).
