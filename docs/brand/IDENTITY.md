# NileOps — Brand Identity & Project Description

Single source of truth for **NileOps** messaging, visual identity, and logo usage across the root `README.md`, GitHub repository metadata, LinkedIn post, and demo video.

---

## Brand Summary

| Attribute | Value |
|---|---|
| **Name** | NileOps |
| **Positioning** | FinTech Product & Problem First — Human-in-the-Loop Retail Banking Operations |
| **Tagline** | *Documents read by AI. Decisions owned by humans.* |
| **Collateral Language** | English-only brand & developer collateral for an Arabic-first Egyptian banking product |

---

## Ready-to-Use Copy Kit

### GitHub About Description
```text
Digital retail banking operations for Egypt — automating Arabic KYC, account opening, and card intake with AI verification and human review.
```
*(139 characters)*

### GitHub Repository Topics
```text
fintech, banking, ai-agents, temporal, ocr, vlm, rag, pgvector, fastapi, react, arabic-nlp, human-in-the-loop
```

### Elevator Pitch
> Opening a bank account, issuing a credit card, or updating KYC in Egypt still means staff manually re-typing Arabic IDs and eyeballing salary letters. **NileOps** turns that paper queue into a guided digital pipeline: customers upload documents, correct OCR fields with an immutable audit trail, and chat with an Arabic policy/status assistant — while bank officers receive cross-validated applications, automated forensic and financial checks on income and guarantee papers, and conflict-free review queues so every final decision is faster, safer, and still 100% human-owned.

### Three Product Pillars

1. **Guided Customer Intake & Immutable Audit Trail**
   - Supports **3 request types (9 sub-types)**: Account Opening (`individual`, `youth`, `minor`), Card Issuance (`prepaid`, `debit`, `credit`), and KYC Updates (`id_renewal`, `address_update`, `full_kyc`).
   - Customers review extracted OCR fields and fix typos freely (with `expiry_date` locked), preserving original values alongside corrections for full officer visibility.
   - Authenticated, customer-scoped **Agentic RAG** assistant powered by `pgvector` answers policy, fee, SLA, and live request-status questions directly in Arabic.

2. **Automated Document Intelligence & Deterministic Guardrails**
   - Durable **Temporal** 2-stage Vision OCR pipeline (Vision extraction → structured LLM parsing) with per-document commits, live progress queries, and safe retries without re-running Stage 1.
   - **14-digit Egyptian National ID decoder & cross-validator** extracting date of birth, gender, and governorate and checking ID expiry, age eligibility, bank account ownership, and cross-document consistency.
   - Employee-only **VLM Document Verification Agent** auditing `proof_of_income` and `guarantee_proof` across image forensics (EXIF, dimensions, blur), freshness/validity windows, salary math & written-out Arabic amounts (*التفقيط*), and cross-document identity — backed by mandatory tool-coverage and fail-safe verdict guardrails.

3. **Conflict-Free, Human-Owned Officer Review**
   - Automated verdicts are strictly preliminary — a human bank officer always owns the final Approve/Reject decision.
   - **Redis** review locks and short-lived decision mutexes prevent duplicate concurrent officer decisions; active verification runs block premature approvals (`409 Conflict` with a stale-timeout safety valve).
   - **S3-compatible document storage** served through an authenticated backend proxy, with strict customer/employee isolation keeping AI forensic and verification outputs invisible to customers.

---

## Visual Identity & Logo System

### Mark Meaning — *Modern Delta Crest*
- **Hexagonal Seal:** Signals both an institutional bank vault/seal and modular distributed infrastructure (Temporal workflows, isolated agents, extensible request handlers).
- **Interlocking Upper Channels:** Forms an abstract **"N"** echoing the branching channels of the Nile Delta and structured pipelines routing documents cleanly through OCR, validation, and verification.
- **Egyptian Gold Delta Base:** Mirrors the Nile Delta silhouette as the foundation of financial trust and human oversight supporting the automated workflows above it.

### Color Palette

Aligned directly with [frontend/src/index.css](../../frontend/src/index.css):

| Token | Hex | Usage |
|---|---|---|
| **Nile Teal** | `#0e4f4c` | Light-surface crest facets, `Ops` wordmark, primary brand UI |
| **Deep Nile Teal** | `#0a3837` | Dark surfaces, hero headers, dark logo backgrounds |
| **Egyptian Gold** | `#b8862b` | Light-surface delta base & brand accent |
| **Light Gold** | `#e6c06a` | Dark-surface delta base & `Ops` wordmark |
| **Warm Parchment** | `#f6f1e7` | Light background surface & dark-surface crest facets |
| **Card Cream** | `#fffdf8` | Elevated card & document surfaces |
| **Deep Ink** | `#14302f` | Primary text & light-surface `Nile` wordmark |

### Typography
- **English lockups & brand collateral:** `IBM Plex Sans` (fallback: `Inter`, `Segoe UI`, system sans-serif), bold (`700`) for wordmark.
- **In-app UI (Arabic-first RTL):** `IBM Plex Sans Arabic`.

### Logo Assets (`docs/brand/`)

| Asset | File | `viewBox` | Best For |
|---|---|---|---|
| Light Icon Mark | [`./nileops-icon.svg`](./nileops-icon.svg) | `128 × 128` | Light favicons, avatars, square badges |
| Dark Icon Mark | [`./nileops-icon-dark.svg`](./nileops-icon-dark.svg) | `128 × 128` | Dark surfaces, video corners, dark avatars |
| Light Horizontal Lockup | [`./nileops-logo-light.svg`](./nileops-logo-light.svg) | `404 × 128` | GitHub Light README, docs, light headers |
| Dark Horizontal Lockup | [`./nileops-logo-dark.svg`](./nileops-logo-dark.svg) | `404 × 128` | GitHub Dark README, banners, video intro/outro |

### GitHub README `<picture>` Snippet

```html
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/nileops-logo-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/brand/nileops-logo-light.svg" />
  <img alt="NileOps" src="docs/brand/nileops-logo-light.svg" width="320" />
</picture>
```
