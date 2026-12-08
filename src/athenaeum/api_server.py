"""
FastAPI server for Athenaeum RAG system.

Provides REST API endpoints for web UIs and direct HTTP access:
- /search: Search for relevant passages (raw vector search)
- /answer: Single-search RAG (simple, fast answers)
- /chat: Interactive chat with autonomous tool calling (multi-search capability)
- /health, /models: Status and metadata endpoints
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from athenaeum.retriever import query_index, retrieve_context, retrieve_context_hybrid

# Get version from package metadata
try:
    from importlib.metadata import version

    __version__ = version("athenaeum")
except Exception:
    __version__ = "0.1.0"  # Fallback for development

# Initialize FastAPI app
# API Gateway proxy integration handles path routing automatically
# Works with both custom domain and /prod stage
app = FastAPI(
    title="Athenaeum API Server",
    description="REST API for RPG knowledge base retrieval and chat",
    version=__version__,
)

# Configure CORS to allow requests from browser-based clients
# Must be configured here (not just in API Gateway) because Lambda proxy
# integration passes through the response from FastAPI
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow all origins - consider restricting in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],  # Expose all headers to the browser
)


# Models for API requests and responses
class SearchRequest(BaseModel):
    query: str
    limit: int = 5
    hybrid: bool = False  # Enable hybrid search (vector + BM25)


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]
    model: str = "gpt-4o-mini"
    temperature: float = 0.3  # Lower for factual RAG accuracy
    max_tokens: int = 4096  # Increased for comprehensive responses
    persona: str | None = None  # Optional: "scribe" (default), "andraax", or custom filename
    skip_classification: bool = False  # Optional: bypass classification even if enabled


def load_classification_prompt(prompt_dir: Path) -> str | None:
    """Load classification prompt if it exists.

    Returns the classification prompt text, or None if not found.
    Classification is opt-in: only active if classification_prompt.md exists.
    """
    classification_file = prompt_dir / "classification_prompt.md"
    if classification_file.exists():
        return classification_file.read_text().strip()
    return None


def classify_question(client, question: str, classification_prompt: str) -> str:
    """Classify a question using the classification prompt.

    Args:
        client: OpenAI client instance
        question: The user's question to classify
        classification_prompt: The classification rules/prompt

    Returns:
        Classification level: "PUBLIC", "GUARDED", or "FORBIDDEN"
    """
    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",  # Fast and cheap for classification
            messages=[
                {"role": "system", "content": classification_prompt},
                {"role": "user", "content": question},
            ],
            temperature=0.0,  # Deterministic classification
            max_tokens=10,  # Single word response
        )
        classification = (response.choices[0].message.content or "").strip().upper()

        # Validate classification is one of the expected values
        if classification in ["PUBLIC", "GUARDED", "FORBIDDEN"]:
            return classification
        else:
            # Default to PUBLIC if we get an unexpected response
            return "PUBLIC"
    except Exception:
        # If classification fails, default to PUBLIC (safer than blocking)
        return "PUBLIC"


def get_index_dir() -> Path:
    """Get the index directory from environment variable or default.

    In Lambda container deployment, index is baked into image at /var/task/index.
    """
    # Check env vars first, then default to Lambda container location
    index_dir = Path(
        os.getenv("INDEX_DIR")
        or os.getenv("ATHENAEUM_INDEX_DIR")
        or "/var/task/index"  # Default for Lambda container deployment
    )
    if not index_dir.exists():
        raise FileNotFoundError(f"Index directory not found: {index_dir}")
    return index_dir


@app.get("/")
def landing_page(request: Request) -> dict[str, Any]:
    """Landing page with API documentation and endpoint links."""
    # Dynamically detect base path from request headers
    # This works with both custom domains (no prefix) and API Gateway (with /prod or other stage)
    base_url = str(request.base_url).rstrip("/")

    # Check for API Gateway stage prefix in headers
    stage_prefix = ""
    if "x-forwarded-prefix" in request.headers:
        # API Gateway sets this header with the stage name
        stage_prefix = request.headers["x-forwarded-prefix"]

    return {
        "name": "Athenaeum API Server",
        "version": "0.1.0",
        "description": "REST API for retrieving from a custom RPG knowledge base using RAG",
        "base_url": base_url + stage_prefix if stage_prefix else base_url,
        "endpoints": [
            {
                "path": f"{stage_prefix}/health",
                "method": "GET",
                "description": "Health check endpoint to verify the server is running",
            },
            {
                "path": f"{stage_prefix}/models",
                "method": "GET",
                "description": "List available models",
            },
            {
                "path": f"{stage_prefix}/search",
                "method": "POST",
                "description": "Search for context chunks matching a query for RAG applications",
                "parameters": {
                    "query": "The search query string",
                    "limit": "Number of results to return (default: 5)",
                },
            },
            {
                "path": f"{stage_prefix}/answer",
                "method": "POST",
                "description": "Generate a single answer using RAG (one search, direct response)",
                "parameters": {
                    "messages": "Array of chat messages with role and content",
                    "model": "Model name (default: gpt-4o-mini)",
                    "temperature": "Sampling temperature (default: 0.3 - lower for factual accuracy)",
                    "max_tokens": "Maximum tokens in response (default: 4096 - ~3000 words)",
                },
            },
            {
                "path": f"{stage_prefix}/chat",
                "method": "POST",
                "description": "Interactive chat with tool calling - LLM can search multiple times as needed",
                "parameters": {
                    "messages": "Array of chat messages with role and content",
                    "model": "Model name (default: gpt-4o-mini)",
                    "temperature": "Sampling temperature (default: 0.3 - lower for factual accuracy)",
                    "max_tokens": "Maximum tokens in response (default: 4096 - ~3000 words)",
                },
                "note": "LLM autonomously decides when and how many times to search the knowledge base",
            },
        ],
        "documentation": f"{stage_prefix}/docs",
        "openapi": f"{stage_prefix}/openapi.json",
    }


@app.get("/health")
def health_check() -> dict[str, str]:
    """Health check endpoint."""
    return {"status": "ok"}


@app.get("/personas")
def list_personas() -> dict[str, Any]:
    """List available personas from system prompt files."""
    prompt_dir = Path(os.getenv("CHAT_SYSTEM_PROMPT_DIR", "/var/task"))
    personas = []

    # Find all *_system_prompt.md files
    if prompt_dir.exists():
        for prompt_file in prompt_dir.glob("*_system_prompt.md"):
            # Extract persona name (e.g., "andraax" from "andraax_system_prompt.md")
            persona_name = prompt_file.stem.replace("_system_prompt", "")
            personas.append(
                {
                    "id": persona_name,
                    "name": persona_name.capitalize(),
                    "file": prompt_file.name,
                }
            )

    # Sort personas alphabetically
    personas.sort(key=lambda x: x["id"])

    return {
        "personas": personas,
        "default": os.getenv("CHAT_SYSTEM_PROMPT_FILE", "")
        .replace("/var/task/", "")
        .replace("_system_prompt.md", "")
        or None,
    }


@app.get("/models")
def list_models() -> dict[str, Any]:
    """List available models endpoint."""
    return {
        "object": "list",
        "data": [
            {
                "id": "athenaeum-index-retrieval",
                "object": "model",
                "created": int(time.time()),
                "owned_by": "athenaeum",
            }
        ],
    }


@app.post("/search")
def search(request: SearchRequest, index_dir: Path = Depends(get_index_dir)) -> dict[str, Any]:
    """
    Search endpoint for RAG.

    This endpoint returns context chunks matching the query for use in RAG applications.

    Supports two search modes:
    - Vector search (default): Pure semantic similarity using embeddings
    - Hybrid search (hybrid=true): Combines vector search with BM25 keyword search
    """
    # Choose retrieval method based on hybrid flag
    if request.hybrid:
        contexts = retrieve_context_hybrid(
            index_dir=index_dir, question=request.query, top_k=request.limit
        )
    else:
        contexts = retrieve_context(
            index_dir=index_dir, question=request.query, top_k=request.limit
        )

    documents = []
    for ctx in contexts:
        documents.append(
            {"id": ctx["metadata"]["path"], "content": ctx["content"], "metadata": ctx["metadata"]}
        )

    return {
        "object": "list",
        "data": documents,
        "model": "athenaeum-index-retrieval",
        "usage": {
            "total_tokens": 0  # Token counting not implemented
        },
    }


@app.post("/answer")
def answer(request: ChatRequest, index_dir: Path = Depends(get_index_dir)) -> dict[str, Any]:
    """
    Answer endpoint with RAG - performs a single search and returns a direct answer.

    This endpoint does one RAG search and generates an answer.
    For interactive chat with multiple searches, use /chat instead.
    System prompt can be customized via CHAT_SYSTEM_PROMPT environment variable.
    """
    # Get optional system prompt from environment
    system_prompt = os.getenv("CHAT_SYSTEM_PROMPT")

    # Extract user query from the last user message
    user_message = None
    for msg in reversed(request.messages):
        if msg.role == "user":
            user_message = msg
            break

    if not user_message:
        return {"error": "No user message found in the chat history"}

    # Query the index using OpenAI with optional system prompt
    result = query_index(
        index_dir=index_dir,
        question=user_message.content,
        top_k=20,
        llm_provider="openai",
        llm_model=request.model,
        system_prompt=system_prompt,
    )

    # Format as OpenAI-compatible response
    return {
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result["answer"]},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.post("/chat")
def chat(request: ChatRequest, index_dir: Path = Depends(get_index_dir)) -> dict[str, Any]:
    """
    Interactive chat endpoint with autonomous tool calling.

    The LLM can decide when and how many times to call the search tool to answer questions.
    This enables multi-step reasoning where the LLM can:
    - Search for initial information
    - Search for related information based on what it found
    - Make multiple searches to gather comprehensive context

    For simple single-search RAG, use /answer instead.
    """
    try:
        from openai import OpenAI
        from openai.types.chat import ChatCompletionMessageFunctionToolCall
    except ImportError:
        return {"error": "OpenAI package not installed. Run: pip install openai"}

    # Initialize OpenAI client
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return {"error": "OPENAI_API_KEY environment variable not set"}

    client = OpenAI(api_key=api_key)

    # Define the search tools for the LLM
    tools: list[Any] = [
        {
            "type": "function",
            "function": {
                "name": "search_knowledge_base",
                "description": "Search the indexed markdown documents for relevant information. Use this when you need specific information about topics, people, places, events, or concepts from the knowledge base.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "The search query to find relevant passages",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results to return (default: 20)",
                            "default": 20,
                        },
                        "hybrid": {
                            "type": "boolean",
                            "description": "Enable hybrid search combining vector similarity with BM25 keyword matching. Use hybrid=true for queries with specific terminology or exact name matches (default: false)",
                            "default": False,
                        },
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_timeline",
                "description": "Search timeline entries within a specific year range. Use this for queries about time periods, date ranges, or questions asking about 'before', 'after', 'between', or 'during' specific years. This performs numerical filtering and returns results sorted chronologically.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "start_year": {
                            "type": "integer",
                            "description": "Starting year (inclusive). Omit for no lower bound (e.g., 'before year X').",
                        },
                        "end_year": {
                            "type": "integer",
                            "description": "Ending year (inclusive). Omit for no upper bound (e.g., 'after year X').",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results to return (default: 20)",
                            "default": 20,
                        },
                    },
                    "required": [],
                },
            },
        },
    ]

    # Get base system prompt (athenaeum grounding rules)
    bundled_prompt = os.path.join(os.path.dirname(__file__), "prompts", "chat_system_prompt.txt")
    try:
        with open(bundled_prompt) as f:
            base_prompt = f.read().strip()
    except FileNotFoundError:
        # Fallback base prompt
        base_prompt = "You are a helpful assistant with access to a knowledge base. Use the search_knowledge_base tool to find relevant information when needed."

    # Get application-specific prompt based on persona parameter (if provided)
    app_prompt = None

    # If persona is specified, try to load that persona file
    if request.persona:
        prompt_dir = Path(os.getenv("CHAT_SYSTEM_PROMPT_DIR", "/var/task"))
        persona_file = prompt_dir / f"{request.persona}_system_prompt.md"
        if persona_file.exists():
            with open(persona_file) as f:
                app_prompt = f.read().strip()

    # If no persona or persona file not found, fall back to CHAT_SYSTEM_PROMPT_FILE env var
    if not app_prompt:
        env_file = os.getenv("CHAT_SYSTEM_PROMPT_FILE")
        if env_file and os.path.exists(env_file):
            with open(env_file) as f:
                app_prompt = f.read().strip()

    # Final fallback: check for direct environment variable override
    if not app_prompt:
        app_prompt = os.getenv("CHAT_SYSTEM_PROMPT")

    # Combine prompts
    system_prompt = f"{base_prompt}\n\n{app_prompt}" if app_prompt else base_prompt

    # Check for classification prompt (opt-in feature)
    classification_level = None
    prompt_dir = Path(os.getenv("CHAT_SYSTEM_PROMPT_DIR", "/var/task"))
    classification_prompt = load_classification_prompt(prompt_dir)

    # Apply classification if enabled and not skipped
    if classification_prompt and not request.skip_classification:
        # Get the user's question (last message)
        user_message = request.messages[-1].content if request.messages else ""
        classification_level = classify_question(client, user_message, classification_prompt)

        # Handle FORBIDDEN - no RAG retrieval, deflect
        if classification_level == "FORBIDDEN":
            # Add instruction to system prompt to deflect
            system_prompt += "\n\nIMPORTANT: The user is asking about FORBIDDEN knowledge. Do not search for this information. Politely deflect in character, acknowledging that some knowledge should remain hidden or is beyond your purview."
            # Remove tools - don't allow any RAG retrieval
            tools = []

        # Handle GUARDED - limited RAG retrieval
        elif classification_level == "GUARDED":
            # Add instruction to be vague
            system_prompt += "\n\nIMPORTANT: The user is asking about GUARDED knowledge. You may search, but keep your answer vague and avoid specific details about powers, methods, or secrets. Acknowledge the topic exists but don't elaborate."
            # Reduce search results for GUARDED topics
            for tool in tools:
                if tool["function"]["name"] == "search_knowledge_base":
                    tool["function"]["parameters"]["properties"]["limit"]["default"] = 2

    # Build messages with system prompt
    messages: list[Any] = [{"role": "system", "content": system_prompt}]
    messages.extend([{"role": msg.role, "content": msg.content} for msg in request.messages])

    # Track all tool calls made during the conversation
    all_tool_calls: list[dict[str, Any]] = []

    # Tool calling loop - allow up to 5 iterations to prevent infinite loops
    max_iterations = 5
    for _ in range(max_iterations):
        # Call LLM with tools
        response = client.chat.completions.create(
            model=request.model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
            temperature=request.temperature,
            max_tokens=request.max_tokens,
        )

        assistant_message = response.choices[0].message

        # Check if LLM wants to call a tool
        if not assistant_message.tool_calls:
            # No tool calls - LLM has the final answer
            return {
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": assistant_message.content},
                        "finish_reason": response.choices[0].finish_reason,
                    }
                ],
                "usage": {
                    "prompt_tokens": response.usage.prompt_tokens if response.usage else 0,
                    "completion_tokens": response.usage.completion_tokens if response.usage else 0,
                    "total_tokens": response.usage.total_tokens if response.usage else 0,
                },
                "tool_calls_made": len(all_tool_calls),  # Track how many search calls were made
                "tool_calls": all_tool_calls,  # Include all tool calls made during conversation
                "classification": classification_level,  # Include classification level if applied
            }

        # Only function tools are defined, so custom tool calls never occur
        function_calls = [
            tc
            for tc in assistant_message.tool_calls
            if isinstance(tc, ChatCompletionMessageFunctionToolCall)
        ]

        # Add assistant message with tool calls to conversation
        messages.append(
            {
                "role": "assistant",
                "content": assistant_message.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": tc.type,
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in function_calls
                ],
            }
        )

        # Execute each tool call
        for tool_call in function_calls:
            if tool_call.function.name == "search_knowledge_base":
                # Parse arguments
                args = json.loads(tool_call.function.arguments)
                query = args.get("query", "")
                limit = args.get("limit", 20)
                hybrid = args.get("hybrid", False)

                # Track this tool call
                all_tool_calls.append(
                    {
                        "id": tool_call.id,
                        "type": tool_call.type,
                        "function": {
                            "name": tool_call.function.name,
                            "arguments": tool_call.function.arguments,
                        },
                    }
                )

                # Execute search (hybrid or vector-only)
                if hybrid:
                    contexts = retrieve_context_hybrid(
                        index_dir=index_dir, question=query, top_k=limit
                    )
                else:
                    contexts = retrieve_context(index_dir=index_dir, question=query, top_k=limit)

                # Format results
                results = []
                for ctx in contexts:
                    results.append(
                        {
                            "content": ctx["content"],
                            "source": ctx["metadata"].get("path", "unknown"),
                            "score": ctx.get("score", 0.0),
                        }
                    )

                # Add tool result to conversation
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": json.dumps(results, indent=2),
                    }
                )

            elif tool_call.function.name == "search_timeline":
                try:
                    # Parse arguments
                    args = json.loads(tool_call.function.arguments)
                    start_year = args.get("start_year")
                    end_year = args.get("end_year")
                    limit = args.get("limit", 10)

                    # Track this tool call
                    all_tool_calls.append(
                        {
                            "id": tool_call.id,
                            "type": "function",
                            "function": {
                                "name": "search_timeline",
                                "arguments": tool_call.function.arguments,
                            },
                        }
                    )

                    # Execute timeline search
                    from athenaeum.retriever import retrieve_timeline

                    timeline_results = retrieve_timeline(
                        index_dir=index_dir, start_year=start_year, end_year=end_year, top_k=limit
                    )

                    # Add tool result to conversation
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": json.dumps(timeline_results, indent=2),
                        }
                    )
                except Exception as e:
                    print(f"Error in timeline search: {e}")
                    import traceback

                    traceback.print_exc()
                    # Return error to LLM
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": json.dumps({"error": str(e)}, indent=2),
                        }
                    )

    # If we hit max iterations, return what we have
    return {
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request.model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Maximum tool call iterations reached.",
                },
                "finish_reason": "length",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "tool_calls_made": len(all_tool_calls),
        "tool_calls": all_tool_calls,
        "classification": classification_level,  # Include classification level if applied
    }
