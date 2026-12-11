"""A loaded index and the lookups built on it: search, read a section, find a name, timeline.

The MCP server and the persona agents both use these, so a model sees the same tools wherever
it runs. The index loads once (from a folder or an s3:// prefix) and stays in memory.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
SNIPPET_CHARS = 700

# Breadcrumbs the indexer writes on each section's second line: "[Timeline > Third Era > Year 3293]"
BREADCRUMB = re.compile(r"^\[(.+)\]$")
# Years in breadcrumbs: "Year 6050", "Date 6050-3-14", "Years 4950 – 6825", or a bare number
YEAR = re.compile(
    r"\[.*?(?:(?:Year|Date|Years|circa Year)\s+)?(\d+)(?:\s*[–—-]\s*(\d+))?\]", re.IGNORECASE
)


def fold(text: str) -> str:
    """Lowercase without diacritics, so "Dænkú", "daenku" and "Daenku" compare equal."""
    text = text.replace("æ", "ae").replace("Æ", "Ae").replace("œ", "oe").replace("Œ", "Oe")
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


@dataclass
class Section:
    """One heading's text in a source file, as the indexer stored it."""

    id: str
    path: str
    heading: str  # breadcrumb, "Loremasters > History"
    title: str  # the heading itself, "History"
    text: str
    parent_path: str  # the indexer's header_path, "/Loremasters/"
    prev_id: str | None = None
    next_id: str | None = None
    start: int = 0

    @property
    def body(self) -> str:
        """Text without the heading and breadcrumb lines."""
        lines = self.text.split("\n")
        drop = 0
        if lines and lines[0].lstrip().startswith("#"):
            drop = 1
            if len(lines) > 1 and BREADCRUMB.match(lines[1].strip()):
                drop = 2
        return "\n".join(lines[drop:]).strip()

    def brief(self, chars: int = SNIPPET_CHARS) -> dict[str, Any]:
        body = self.body
        snippet = body if len(body) <= chars else body[:chars].rsplit(" ", 1)[0] + " …"
        return {"id": self.id, "path": self.path, "heading": self.heading, "text": snippet}


@dataclass
class Library:
    """An index loaded into memory."""

    index_dir: Path
    embed_model: str = DEFAULT_EMBED_MODEL
    sections: dict[str, Section] = field(default_factory=dict)

    # ---------------------------------------------------------------- loading

    @classmethod
    def open(cls, source: str | Path, embed_model: str = DEFAULT_EMBED_MODEL) -> Library:
        """Load from a folder, or from an s3://bucket/prefix/ (downloaded to a temp folder first)."""
        source = str(source)
        index_dir = _download(source) if source.startswith("s3://") else Path(source)
        lib = cls(index_dir=index_dir, embed_model=embed_model)
        lib._load()
        return lib

    def _load(self) -> None:
        from llama_index.core import StorageContext, load_index_from_storage
        from llama_index.vector_stores.faiss import FaissVectorStore

        from athenaeum.utils import setup_settings

        setup_settings(embed_model=self.embed_model)
        vector_store = FaissVectorStore.from_persist_path(str(self.index_dir / "faiss.index"))
        storage = StorageContext.from_defaults(
            persist_dir=str(self.index_dir), vector_store=vector_store
        )
        self._index = load_index_from_storage(storage)
        for node in self._index.docstore.docs.values():
            self.sections[node.node_id] = _section(node)
        log.info("library loaded: %d sections from %s", len(self.sections), self.index_dir)

    @cached_property
    def _hybrid(self) -> Any:
        from llama_index.core.llms import MockLLM
        from llama_index.core.retrievers import QueryFusionRetriever
        from llama_index.core.retrievers.fusion_retriever import FUSION_MODES
        from llama_index.retrievers.bm25 import BM25Retriever

        k = 40  # each retriever's depth before fusion; search() trims to the caller's limit
        return QueryFusionRetriever(
            retrievers=[
                self._index.as_retriever(similarity_top_k=k),
                BM25Retriever.from_defaults(docstore=self._index.docstore, similarity_top_k=k),
            ],
            similarity_top_k=k,
            num_queries=1,  # no query rewriting, so no LLM is called
            llm=MockLLM(),
            mode=FUSION_MODES.RECIPROCAL_RANK,
            use_async=False,
        )

    @cached_property
    def _folded(self) -> dict[str, str]:
        return {sid: fold(s.text) for sid, s in self.sections.items()}

    # ---------------------------------------------------------------- lookups

    def search(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        """Hybrid search: meaning (embeddings) and exact words (BM25), fused by rank."""
        limit = max(1, min(limit, 20))
        hits = self._hybrid.retrieve(query)[:limit]
        out = []
        for hit in hits:
            section = self.sections.get(hit.node.node_id)
            if section:
                out.append({**section.brief(), "score": round(float(hit.score or 0), 4)})
        return out

    def read_section(self, section_id: str) -> dict[str, Any]:
        """A section's full text, with its subsections and neighbours to read next."""
        section = self.sections.get(section_id)
        if section is None:
            raise KeyError(
                f"No section with id {section_id!r}. Use an id from search_lore or lookup_name."
            )
        children_path = f"{section.parent_path}{section.title}/"
        children = sorted(
            (
                s
                for s in self.sections.values()
                if s.path == section.path and s.parent_path == children_path
            ),
            key=lambda s: s.start,
        )
        return {
            "id": section.id,
            "path": section.path,
            "heading": section.heading,
            "text": section.body,
            "subsections": [{"id": c.id, "title": c.title} for c in children],
            "previous_id": section.prev_id,
            "next_id": section.next_id,
        }

    def lookup_name(self, name: str, limit: int = 10) -> dict[str, Any]:
        """Sections that mention a name (spelling and diacritics ignored), most mentions first;
        sections titled with the name come first."""
        needle = fold(name).strip()
        if len(needle) < 2:
            raise ValueError("Give a name of at least two characters.")
        pattern = re.compile(rf"\b{re.escape(needle)}\b")
        found = []
        for sid, text in self._folded.items():
            count = len(pattern.findall(text))
            if count:
                section = self.sections[sid]
                titled = needle in fold(section.title)
                found.append((titled, count, section))
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return {
            "name": name,
            "sections_found": len(found),
            "results": [
                {**s.brief(300), "mentions": n} for _, n, s in found[: max(1, min(limit, 25))]
            ],
        }

    def timeline(
        self, start_year: int | None = None, end_year: int | None = None, limit: int = 25
    ) -> list[dict[str, Any]]:
        """Dated entries whose year (or year range) overlaps [start_year, end_year], in order."""
        entries = []
        for section in self.sections.values():
            m = YEAR.search(section.text)
            if not m:
                continue
            first = int(m.group(1))
            last = int(m.group(2)) if m.group(2) else first
            if end_year is not None and first > end_year:
                continue
            if start_year is not None and last < start_year:
                continue
            entries.append((first, last, section))
        entries.sort(key=lambda e: (e[0], e[1]))
        return [
            {**s.brief(500), "year": first, **({"year_end": last} if last != first else {})}
            for first, last, s in entries[: max(1, min(limit, 60))]
        ]

    def overview(self) -> dict[str, Any]:
        """What the library holds: source files and their section counts."""
        files: dict[str, int] = {}
        for s in self.sections.values():
            files[s.path] = files.get(s.path, 0) + 1
        return {"sections": len(self.sections), "files": dict(sorted(files.items()))}


def _section(node: Any) -> Section:
    meta = node.metadata or {}
    text = node.get_content()
    lines = text.split("\n")
    first = lines[0].strip() if lines else ""
    title = first.lstrip("#").strip() if first.startswith("#") else ""
    crumb = BREADCRUMB.match(lines[1].strip()) if len(lines) > 1 else None
    parent_path = meta.get("header_path", "/")
    if crumb:
        heading = crumb.group(1)
    else:
        parts = [p for p in parent_path.split("/") if p] + ([title] if title else [])
        heading = " > ".join(parts)
    rel = node.relationships or {}

    def rel_id(key: str) -> str | None:
        info = rel.get(key)
        return getattr(info, "node_id", None)

    return Section(
        id=node.node_id,
        path=meta.get("source_path", "unknown"),
        heading=heading,
        title=title or heading.rsplit(" > ", 1)[-1],
        text=text,
        parent_path=parent_path,
        prev_id=rel_id("2"),
        next_id=rel_id("3"),
        start=node.start_char_idx or 0,
    )


def _download(uri: str) -> Path:
    """Copy every object under an s3:// prefix to a local folder (once per prefix per process)."""
    import boto3

    bucket, _, prefix = uri[len("s3://") :].partition("/")
    prefix = prefix.rstrip("/") + "/" if prefix else ""
    dest = (
        Path(os.environ.get("ATHENAEUM_CACHE", "/tmp/athenaeum-index"))  # nosec B108 (Lambda: /tmp is the only writable dir)
        / hashlib.sha1(uri.encode(), usedforsecurity=False).hexdigest()[:12]
    )
    s3 = boto3.client("s3")
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith("/"):
                continue
            target = dest / key[len(prefix) :]
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or target.stat().st_size != obj["Size"]:
                s3.download_file(bucket, key, str(target))
            count += 1
    if count == 0:
        raise FileNotFoundError(f"No index files under {uri}")
    log.info("downloaded %d index files from %s", count, uri)
    return dest
