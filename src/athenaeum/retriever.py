"""
Query and retrieval functions for the FAISS-backed index.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from llama_index.core import StorageContext, load_index_from_storage
from llama_index.core.retrievers import QueryFusionRetriever
from llama_index.core.retrievers.fusion_retriever import FUSION_MODES
from llama_index.retrievers.bm25 import BM25Retriever
from llama_index.vector_stores.faiss import FaissVectorStore

from athenaeum.utils import setup_settings


def _load_index_storage(index_dir: Path) -> StorageContext:
    """Load FAISS vector store and storage context from disk."""
    if not index_dir.exists():
        raise FileNotFoundError(
            f"Index directory not found: {index_dir}\n"
            f"Build an index first with: athenaeum index <source_dir> --output {index_dir}"
        )

    faiss_path = index_dir / "faiss.index"
    if not faiss_path.exists():
        raise FileNotFoundError(
            f"FAISS index file not found: {faiss_path}\n"
            f"The directory exists but doesn't contain a valid index.\n"
            f"Build an index first with: athenaeum index <source_dir> --output {index_dir}"
        )

    vector_store = FaissVectorStore.from_persist_path(str(faiss_path))
    return StorageContext.from_defaults(
        persist_dir=str(index_dir),
        vector_store=vector_store,
    )


def query_index(
    index_dir: Path,
    question: str,
    embed_model: str = "sentence-transformers/all-MiniLM-L6-v2",
    llm_provider: str = "openai",
    llm_model: str = "gpt-4o-mini",
    top_k: int = 20,
    system_prompt: str | None = None,
) -> dict[str, Any]:
    """
    Query an existing index with a question and generate an answer.

    Uses sentence-transformers for embeddings (must match indexing model).
    LLM provider can be OpenAI, AWS Bedrock, or others.

    Args:
        index_dir: Path to the index directory
        question: The query to search for
        embed_model: HuggingFace embedding model (default: sentence-transformers/all-MiniLM-L6-v2)
        llm_provider: LLM provider - "openai", "bedrock", etc. (default: "openai")
        llm_model: Model name for the LLM provider (default: gpt-4o-mini for OpenAI)
        top_k: Number of results to return
        system_prompt: Optional system prompt to guide the LLM's behavior

    Returns:
        Dict with 'answer' and 'sources' keys
    """
    from llama_index.core.prompts import PromptTemplate

    setup_settings(embed_model=embed_model, llm_provider=llm_provider, llm_model=llm_model)
    storage_context = _load_index_storage(index_dir)
    index = load_index_from_storage(storage_context)

    # Create query engine with optional system prompt
    query_engine_kwargs: dict[str, Any] = {"similarity_top_k": top_k}
    if system_prompt:
        # Create a custom template that includes the system prompt
        qa_template = PromptTemplate(
            f"{system_prompt}\n\n"
            "Context information is below.\n"
            "---------------------\n"
            "{context_str}\n"
            "---------------------\n"
            "Given the context information and not prior knowledge, "
            "answer the query.\n"
            "Query: {query_str}\n"
            "Answer: "
        )
        query_engine_kwargs["text_qa_template"] = qa_template

    qe = index.as_query_engine(**query_engine_kwargs)
    resp = qe.query(question)

    # Extract sources
    sources = []
    if hasattr(resp, "source_nodes") and resp.source_nodes:
        for n in resp.source_nodes:
            node = getattr(n, "node", n)
            sources.append(
                {
                    "path": (node.metadata or {}).get("source_path", "unknown"),
                    "score": getattr(n, "score", None),
                }
            )

    return {"answer": str(resp), "sources": sources}


def retrieve_context(
    index_dir: Path,
    question: str,
    embed_model: str = "sentence-transformers/all-MiniLM-L6-v2",
    top_k: int = 20,
    metadata_filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Retrieve context chunks for a query without generating an answer.

    Uses sentence-transformers for embeddings (must match indexing model).

    Args:
        index_dir: Path to the index directory
        question: The query to search for
        embed_model: HuggingFace embedding model (default: sentence-transformers/all-MiniLM-L6-v2)
        top_k: Number of results to return
        metadata_filters: Optional filters to apply to metadata
                         Example: {"entities": {"contains": "Schrek"}}
                                 {"tags": {"contains": "jerak-ahrenreth"}}
                                 {"filename": {"equals": "schrek"}}

    Returns:
        List of dicts with 'content' and 'metadata' keys
    """
    from llama_index.core.vector_stores import FilterOperator, MetadataFilter, MetadataFilters

    setup_settings(embed_model=embed_model)
    storage_context = _load_index_storage(index_dir)
    index = load_index_from_storage(storage_context)

    # Build metadata filters if provided
    filters = None
    if metadata_filters:
        filter_list: list[MetadataFilter | MetadataFilters] = []
        for key, condition in metadata_filters.items():
            if isinstance(condition, dict):
                if "contains" in condition:
                    # For list fields like entities, tags, sections
                    filter_list.append(
                        MetadataFilter(
                            key=key, value=condition["contains"], operator=FilterOperator.CONTAINS
                        )
                    )
                elif "equals" in condition:
                    filter_list.append(
                        MetadataFilter(
                            key=key, value=condition["equals"], operator=FilterOperator.EQ
                        )
                    )
            else:
                # Direct value - assume equality
                filter_list.append(
                    MetadataFilter(key=key, value=condition, operator=FilterOperator.EQ)
                )

        if filter_list:
            filters = MetadataFilters(filters=filter_list)

    retriever = index.as_retriever(similarity_top_k=top_k, filters=filters)
    nodes = retriever.retrieve(question)

    # Extract context and metadata
    contexts = []
    for node in nodes:
        contexts.append(
            {
                "content": node.get_content(),
                "metadata": {
                    "path": (node.metadata or {}).get("source_path", "unknown"),
                    "score": getattr(node, "score", None),
                },
            }
        )

    return contexts


def retrieve_context_hybrid(
    index_dir: Path,
    question: str,
    embed_model: str = "sentence-transformers/all-MiniLM-L6-v2",
    top_k: int = 20,
    vector_weight: float = 0.5,  # noqa: ARG001 - reserved; RRF ignores weights
) -> list[dict[str, Any]]:
    """
    Retrieve context chunks using hybrid search (vector + BM25 keyword search).

    Combines semantic vector search with traditional keyword search using BM25.
    Results are fused using Reciprocal Rank Fusion (RRF), which combines rankings
    from both methods to produce a final ranked list.

    This is particularly effective for:
    - Queries with specific terminology (e.g., "Twelve Adherents", "Schrek's powers")
    - Exact name/title matches that might have low semantic similarity
    - Questions where both semantic meaning AND exact keywords matter

    How it works:
    1. Vector retriever finds top_k results based on semantic similarity
    2. BM25 retriever finds top_k results based on keyword matching (TF-IDF style)
    3. Reciprocal Rank Fusion combines the rankings:
       - Each result gets score = 1/(rank + 60) from each retriever
       - Final score is the sum of scores from both retrievers
       - Results are re-ranked by final score
    4. Top top_k results from the fused ranking are returned

    The vector_weight parameter isn't directly used in RRF, but both retrievers
    search for top_k results each, so you get comprehensive coverage.

    Args:
        index_dir: Path to the index directory
        question: The query to search for
        embed_model: HuggingFace embedding model (default: sentence-transformers/all-MiniLM-L6-v2)
        top_k: Number of results to return from each retriever AND from final fusion
        vector_weight: Reserved for future use (currently not used by RRF)

    Returns:
        List of dicts with 'content' and 'metadata' keys, ranked by hybrid fusion

    Example:
        # Query "Twelve Adherents" will get:
        # - High BM25 score for exact "Twelve Adherents" text match
        # - Semantic score for related concepts (members, council, etc.)
        # - Fusion ranking combines both signals

        results = retrieve_context_hybrid(
            index_dir=Path("index"),
            question="List the Twelve Adherents",
            top_k=20
        )
    """
    setup_settings(embed_model=embed_model)
    storage_context = _load_index_storage(index_dir)
    index = load_index_from_storage(storage_context)

    # Create vector retriever (semantic search)
    vector_retriever = index.as_retriever(similarity_top_k=top_k)

    # Create BM25 retriever (keyword search)
    # BM25Retriever needs access to all documents from the docstore
    bm25_retriever = BM25Retriever.from_defaults(
        docstore=index.docstore,
        similarity_top_k=top_k,
    )

    # Create fusion retriever that combines both
    # QueryFusionRetriever uses Reciprocal Rank Fusion by default
    fusion_retriever = QueryFusionRetriever(
        retrievers=[vector_retriever, bm25_retriever],
        similarity_top_k=top_k,  # Final number of results after fusion
        num_queries=1,  # Don't generate query variations, use query as-is
        mode=FUSION_MODES.RECIPROCAL_RANK,  # Use RRF algorithm
        use_async=False,  # Synchronous execution
    )

    # Retrieve using hybrid search
    nodes = fusion_retriever.retrieve(question)

    # Extract context and metadata
    contexts = []
    for node in nodes:
        contexts.append(
            {
                "content": node.get_content(),
                "metadata": {
                    "path": (node.metadata or {}).get("source_path", "unknown"),
                    "score": getattr(node, "score", None),
                },
            }
        )

    return contexts


def retrieve_timeline(
    index_dir: Path,
    start_year: int | None = None,
    end_year: int | None = None,
    embed_model: str = "sentence-transformers/all-MiniLM-L6-v2",
    top_k: int = 20,
) -> list[dict[str, Any]]:
    """
    Retrieve timeline entries within a year range.

    This performs numerical filtering on timeline entries by extracting years
    from breadcrumb annotations like "[Third Era Timeline > Year 6050]".

    Unlike semantic search, this finds all entries where the year number falls
    within the specified range, making it ideal for queries like:
    - "What happened between 6000 and 6500?"
    - "Events after year 6000"
    - "Timeline before year 1000"

    Args:
        index_dir: Path to the index directory
        start_year: Starting year (inclusive), None means no lower bound
        end_year: Ending year (inclusive), None means no upper bound
        embed_model: HuggingFace embedding model (must match indexing model)
        top_k: Maximum number of results to return (after filtering)

    Returns:
        List of dicts with 'content', 'metadata', and 'year' keys, sorted by year

    Example:
        # Find events between years 6000-6500
        results = retrieve_timeline(
            index_dir=Path("index"),
            start_year=6000,
            end_year=6500,
            top_k=20
        )
    """
    setup_settings(embed_model=embed_model)
    storage_context = _load_index_storage(index_dir)
    index = load_index_from_storage(storage_context)

    # Get all nodes from the docstore
    all_nodes = list(index.docstore.docs.values())

    # Pattern to extract year from breadcrumb:
    # Matches: [... > Year 6050], [... > Date 6050-3-14], [... > Years 4950 – 6825]
    # Also matches plain numbers in breadcrumbs: [... > 4131], [Timeline > Second Era > 4131]
    year_pattern = re.compile(
        r"\[.*?(?:(?:Year|Date|Years|circa Year)\s+)?(\d+)(?:\s*[–—-]\s*(\d+))?\]", re.IGNORECASE
    )

    matching_entries: list[dict[str, Any]] = []
    for node in all_nodes:
        text = node.get_content()

        # Look for year in breadcrumb
        match = year_pattern.search(text)
        if match:
            year_start = int(match.group(1))
            year_end = int(match.group(2)) if match.group(2) else year_start

            # Check if the entry's year range overlaps with the query range
            # Entry range: [year_start, year_end]
            # Query range: [start_year, end_year]

            # Skip if entry is entirely before query range
            if end_year is not None and year_start > end_year:
                continue
            # Skip if entry is entirely after query range
            if start_year is not None and year_end < start_year:
                continue

            # This entry overlaps with the query range
            matching_entries.append(
                {
                    "content": text,
                    "metadata": {
                        "path": (node.metadata or {}).get("source_path", "unknown"),
                        "year": year_start,  # Use start year for sorting
                        "year_end": year_end if year_end != year_start else None,
                    },
                    "year": year_start,
                }
            )

    # Sort by year (ascending)
    matching_entries.sort(key=lambda x: x["year"])

    # Limit results
    return matching_entries[:top_k]
