import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Union

import yaml

from app.config import settings

MAX_CHUNK_CHARS = 1800
CHUNK_OVERLAP_CHARS = 200
_HEADING_PATTERN = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
_FRONTMATTER_PATTERN = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)


@dataclass
class ChunkRecord:
    """Single self-contained knowledge base chunk ready for embedding."""

    source_file: str
    chunk_index: int
    title: str
    section_heading: Optional[str]
    category: Optional[str]
    service_type: Optional[str]
    content: str
    metadata_json: dict[str, Any]
    content_hash: str


def resolve_kb_dir(kb_dir: Optional[Union[str, Path]] = None) -> Path:
    """Resolve the knowledge base directory against the backend root when relative."""
    target = Path(kb_dir or settings.KNOWLEDGE_BASE_DIR)
    if target.is_absolute():
        return target
    backend_root = Path(__file__).resolve().parents[3]
    return backend_root / target


def iter_kb_markdown_files(kb_dir: Path) -> list[Path]:
    """Return sorted knowledge base markdown files excluding README.md."""
    if not kb_dir.exists() or not kb_dir.is_dir():
        return []
    return sorted(
        p for p in kb_dir.glob("*.md")
        if p.is_file() and p.name.lower() != "readme.md"
    )


def compute_kb_hash(kb_dir: Path) -> str:
    """Compute a deterministic SHA-256 digest over all knowledge base markdown files."""
    hasher = hashlib.sha256()
    for path in iter_kb_markdown_files(kb_dir):
        hasher.update(path.name.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    """Parse optional YAML frontmatter and return (metadata, body_markdown)."""
    match = _FRONTMATTER_PATTERN.match(raw_text)
    if not match:
        return {}, raw_text.strip()
    try:
        loaded = yaml.safe_load(match.group(1)) or {}
        metadata = loaded if isinstance(loaded, dict) else {}
    except yaml.YAMLError:
        metadata = {}
    body = raw_text[match.end():].strip()
    return metadata, body


def _split_oversized_text(prefix: str, body: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split a long section along paragraph boundaries while preserving the heading prefix."""
    full_text = f"{prefix}\n\n{body}".strip() if prefix else body.strip()
    if len(full_text) <= max_chars:
        return [full_text]

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    if not paragraphs:
        return [full_text[:max_chars]]

    chunks: list[str] = []
    current_parts: list[str] = []
    prefix_len = len(prefix) + 2 if prefix else 0

    for para in paragraphs:
        candidate_body = "\n\n".join(current_parts + [para])
        if current_parts and (prefix_len + len(candidate_body) > max_chars):
            chunk_body = "\n\n".join(current_parts)
            chunks.append(f"{prefix}\n\n{chunk_body}".strip() if prefix else chunk_body)
            tail = current_parts[-1]
            overlap = tail[-CHUNK_OVERLAP_CHARS:] if len(tail) > CHUNK_OVERLAP_CHARS else tail
            current_parts = [overlap, para] if (prefix_len + len(overlap) + len(para) + 2 <= max_chars) else [para]
        else:
            current_parts.append(para)

    if current_parts:
        chunk_body = "\n\n".join(current_parts)
        chunks.append(f"{prefix}\n\n{chunk_body}".strip() if prefix else chunk_body)

    return chunks


def _extract_sections(body: str, doc_title: str) -> list[tuple[Optional[str], str]]:
    """Split markdown body by ## and ### headings, keeping active ## context."""
    sections: list[tuple[Optional[str], str]] = []
    active_h2: Optional[str] = None
    active_h3: Optional[str] = None
    buffer: list[str] = []

    def flush() -> None:
        text = "\n".join(buffer).strip()
        buffer.clear()
        if not text or text == "---":
            return
        if active_h2 and active_h3:
            heading_label = f"{active_h2} > {active_h3}"
            prefix = f"# {doc_title}\n## {active_h2}\n### {active_h3}"
        elif active_h2:
            heading_label = active_h2
            prefix = f"# {doc_title}\n## {active_h2}"
        else:
            heading_label = doc_title
            prefix = f"# {doc_title}"

        for piece in _split_oversized_text(prefix, text):
            sections.append((heading_label, piece))

    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# ") and not stripped.startswith("## "):
            # Top-level H1 is already captured as doc_title.
            continue
        match = _HEADING_PATTERN.match(stripped)
        if match:
            flush()
            level, heading_text = match.group(1), match.group(2).strip()
            if level == "##":
                active_h2 = heading_text
                active_h3 = None
            else:
                active_h3 = heading_text
        else:
            buffer.append(line)

    flush()
    return sections


def load_and_chunk_knowledge_base(kb_dir: Path) -> list[ChunkRecord]:
    """Load all markdown files in kb_dir and split them into self-contained ChunkRecords."""
    records: list[ChunkRecord] = []
    for path in iter_kb_markdown_files(kb_dir):
        raw_text = path.read_text(encoding="utf-8")
        metadata, body = parse_frontmatter(raw_text)
        doc_title = str(metadata.get("title") or path.stem).strip()
        category = str(metadata["category"]).strip() if metadata.get("category") else None
        service_type = str(metadata["service_type"]).strip() if metadata.get("service_type") else None

        sections = _extract_sections(body, doc_title)
        for idx, (section_heading, content) in enumerate(sections):
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            chunk_meta = dict(metadata)
            chunk_meta["source_file"] = path.name
            chunk_meta["section_heading"] = section_heading
            records.append(
                ChunkRecord(
                    source_file=path.name,
                    chunk_index=idx,
                    title=doc_title,
                    section_heading=section_heading,
                    category=category,
                    service_type=service_type,
                    content=content,
                    metadata_json=chunk_meta,
                    content_hash=content_hash,
                )
            )
    return records
