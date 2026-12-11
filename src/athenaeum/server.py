"""The athenaeum service: MCP for AI assistants, persona chat for a web app, one process.

    uvicorn athenaeum.server:create_app --factory --port 8080

Routes:
  /mcp                    MCP (streamable HTTP, stateless); Cognito sign-in unless ATHENAEUM_NO_AUTH=1
  /authorize /callback /token /register /.well-known/...   the sign-in relay (see auth.py)
  GET  /api/personas      {personas: [{id, name, tagline, greeting}], default}
  POST /api/chat?persona= Vercel AI SDK v7 chat (UI message stream)
  GET  /health
  anything else           the 2025 REST API (athenaeum.api_server), when ATHENAEUM_LEGACY_API=1

Environment:
  ATHENAEUM_INDEX           index folder or s3://bucket/prefix/ (required)
  ATHENAEUM_PERSONAS        folder of persona .md files (required for /api/*)
  ATHENAEUM_NAME            service name shown to MCP clients ("athenaeum")
  ATHENAEUM_WORLD           what the library is about, for the house rules ("this world")
  ATHENAEUM_MCP_INSTRUCTIONS  file with the MCP server's instructions (else a generic paragraph)
  ATHENAEUM_PUBLIC_URL      https://api.example.com (for sign-in and allowed hosts)
  ATHENAEUM_CORS_ORIGINS    comma-separated origins allowed to call /api/*
  ATHENAEUM_MODEL           pydantic_ai model name (anthropic:claude-opus-5-5)
  ANTHROPIC_API_KEY, or ANTHROPIC_API_KEY_SECRET naming a Secrets Manager secret
  COGNITO_ISSUER, COGNITO_CLIENT_ID, COGNITO_DOMAIN, ATHENAEUM_INVITES (SSM parameter)
  ATHENAEUM_STATE_KEY, or ATHENAEUM_STATE_KEY_SECRET (Secrets Manager): signs the login relay
  ATHENAEUM_NO_AUTH=1       local testing only: /mcp without sign-in
  ATHENAEUM_CHAT_PER_HOUR   chat requests per client address per hour, per instance (60)

Logging: one JSON line on stdout per event (CloudWatch Logs on Lambda), {"event": ...}:
  chat_question   persona, ip, chat (conversation id), turn, question
  chat_answer     ... duration_ms, answer, tools [{tool, args}], model_requests, tokens
  chat_error      ... the error text the reader was shown
  chat_cancelled  the reader stopped or left before the answer finished
  chat_rejected   persona, ip, status, error (unknown persona, rate limit, too long, bad body)
  mcp_tool_call   tool, args, status, duration_ms (MCP)
Questions and answers are cut at 4,000 characters.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from athenaeum.library import Library

log = logging.getLogger("athenaeum.server")

MAX_CHAT_BYTES = 400_000  # a long conversation with tool results; beyond this, start a new one
MAX_CHAT_MESSAGES = 80

DEFAULT_MCP_INSTRUCTIONS = """\
Search a library of source material about {world}. Use lookup_name for named people, places and
things, search_lore for subjects, timeline for dates, and read_section to read a result in full.
Quote and cite what you find (the heading tells the reader where it is); say so when the library
does not cover something rather than filling the gap."""


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"{name} is not set")
    return value


def secret(name: str) -> str:
    import boto3

    value = boto3.client("secretsmanager").get_secret_value(SecretId=name)["SecretString"]
    return str(value).strip()


class LibraryLoader:
    """The library, loaded once in the background so the server answers /health at once."""

    def __init__(self, source: str):
        self.source = source
        self.ready = threading.Event()
        self.error: BaseException | None = None
        self._library: Library | None = None
        threading.Thread(target=self._load, name="library-load", daemon=True).start()

    def _load(self) -> None:
        try:
            started = time.monotonic()
            self._library = Library.open(self.source)
            log.info("library ready in %.1fs", time.monotonic() - started)
        except BaseException as e:
            self.error = e
            log.exception("library failed to load from %s", self.source)
        finally:
            self.ready.set()

    def __call__(self) -> Library:
        self.ready.wait(timeout=120)
        if self._library is None:
            raise RuntimeError(f"library unavailable: {self.error}")
        return self._library


class RateLimit:
    """Requests per client address in a sliding hour, in memory (per instance: a speed bump; the
    API Gateway throttle and the Anthropic workspace limit are the real caps)."""

    def __init__(self, per_hour: int):
        self.per_hour = per_hour
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.time()
        q = self.hits[key]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= self.per_hour:
            return False
        q.append(now)
        return True


def client_address(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return str(forwarded.split(",")[0].strip() or (request.client.host if request.client else "?"))


def log_event(event: str, record: dict[str, Any]) -> None:
    """One JSON line on stdout (CloudWatch Logs on Lambda): {"event": ..., ...}."""
    sys.stdout.write(json.dumps({"event": event, **record}, default=str, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def log_tool_call(record: dict[str, Any]) -> None:
    log_event("mcp_tool_call", record)


LOG_TEXT = 4000  # characters of a question or answer kept in the log


def clip(text: str, limit: int = LOG_TEXT) -> str:
    return text if len(text) <= limit else text[:limit] + f"… [{len(text) - limit} more]"


def last_user_text(messages: list[Any]) -> str:
    """The text of the last user message in an AI SDK message list (the question just asked)."""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            parts = m.get("parts") or []
            return "\n".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
            )
    return ""


def run_summary(result: Any) -> dict[str, Any]:
    """What a finished agent run did: its answer, the tools it called, and the tokens it used."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    tools = [
        {"tool": p.tool_name, "args": p.args_as_dict()}
        for m in result.new_messages()
        if isinstance(m, ModelResponse)
        for p in m.parts
        if isinstance(p, ToolCallPart)
    ]
    usage = result.usage()
    return {
        "answer": clip(str(result.output)),
        "tools": tools,
        "model_requests": usage.requests,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
    }


def stream_errors(chunk: Any) -> list[str]:
    """Error messages in a chunk of an AI SDK UI message stream ("data: {"type":"error",...}")."""
    text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
    errors = []
    for line in text.splitlines():
        if line.startswith("data:") and '"error"' in line:
            try:
                data = json.loads(line[5:])
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("type") == "error":
                errors.append(str(data.get("errorText", "")))
    return errors


def create_app() -> ASGIApp:
    from athenaeum.mcp_server import create_server

    logging.basicConfig(level=logging.INFO)
    for noisy in ("httpx", "sentence_transformers", "faiss"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    name = env("ATHENAEUM_NAME", "athenaeum")
    world = env("ATHENAEUM_WORLD", "this world")
    public = env("ATHENAEUM_PUBLIC_URL", "http://localhost:8080").rstrip("/")
    library = LibraryLoader(env("ATHENAEUM_INDEX"))

    instructions_file = os.environ.get("ATHENAEUM_MCP_INSTRUCTIONS")
    instructions = (
        Path(instructions_file).read_text(encoding="utf-8").strip()
        if instructions_file
        else DEFAULT_MCP_INSTRUCTIONS.format(world=world)
    )

    # ---------------------------------------------------------------- MCP and sign-in
    mcp_kwargs: dict[str, Any] = {}
    relay = None
    if os.environ.get("ATHENAEUM_NO_AUTH") != "1":
        from athenaeum.auth import CognitoConfig, CognitoVerifier, LoginRelay

        state_key = os.environ.get("ATHENAEUM_STATE_KEY") or secret(
            env("ATHENAEUM_STATE_KEY_SECRET")
        )
        config = CognitoConfig(
            issuer=env("COGNITO_ISSUER"),
            client_id=env("COGNITO_CLIENT_ID"),
            domain=env("COGNITO_DOMAIN").rstrip("/"),
            invites=env("ATHENAEUM_INVITES"),
            state_key=state_key.encode(),
        )
        relay = LoginRelay(config, public)
        mcp_kwargs = {
            "token_verifier": CognitoVerifier(config),
            # Cognito access tokens carry no audience, so the resource is not checked against them.
            "auth": AuthSettings(
                issuer_url=public,  # type: ignore[arg-type]  # a str keeps it without a trailing /
                resource_server_url=f"{public}/mcp",  # type: ignore[arg-type]
                validate_token_resource=False,
            ),
        }
    server = create_server(
        library, name=name, instructions=instructions, on_call=log_tool_call, **mcp_kwargs
    )
    if relay:
        for path, (method, handler) in relay.routes().items():
            server.custom_route(path, methods=[method])(handler)

    # ---------------------------------------------------------------- persona chat
    personas_dir = os.environ.get("ATHENAEUM_PERSONAS")
    agents: dict[str, Any] = {}
    personas: dict[str, Any] = {}
    if personas_dir:
        from pydantic_ai.ui.vercel_ai import VercelAIAdapter

        from athenaeum.agent import DEFAULT_MODEL, USAGE_LIMITS, build_agent, load_personas

        if not os.environ.get("ANTHROPIC_API_KEY") and os.environ.get("ANTHROPIC_API_KEY_SECRET"):
            os.environ["ANTHROPIC_API_KEY"] = secret(os.environ["ANTHROPIC_API_KEY_SECRET"])
        personas = load_personas(personas_dir)
        model = env("ATHENAEUM_MODEL", DEFAULT_MODEL)
        agents = {
            pid: build_agent(p, library, world=world, model=model) for pid, p in personas.items()
        }
        default_persona = next(iter(personas))
        limiter = RateLimit(int(env("ATHENAEUM_CHAT_PER_HOUR", "60")))

        @server.custom_route("/api/personas", methods=["GET"])
        async def list_personas(_request: Request) -> Response:
            return JSONResponse(
                {"personas": [p.public() for p in personas.values()], "default": default_persona},
                headers={"Cache-Control": "public, max-age=300"},
            )

        @server.custom_route("/api/chat", methods=["POST"])
        async def chat(request: Request) -> Response:
            persona = request.query_params.get("persona") or default_persona
            ip = client_address(request)
            started = time.monotonic()

            def reject(status: int, error: str) -> Response:
                log_event(
                    "chat_rejected",
                    {"persona": persona, "ip": ip, "status": status, "error": error},
                )
                return JSONResponse({"error": error}, status_code=status)

            agent = agents.get(persona)
            if agent is None:
                return reject(404, f"unknown persona {persona!r}")
            if not limiter.allow(ip):
                return reject(429, "Too many questions for now; try again in a while.")
            body = await request.body()  # Starlette keeps it for the adapter to read again
            if len(body) > MAX_CHAT_BYTES:
                return reject(413, "This conversation is too long; start a new one.")
            try:
                payload = json.loads(body)
                messages = payload.get("messages") or []
            except (ValueError, AttributeError):
                return reject(400, "invalid request body")
            if len(messages) > MAX_CHAT_MESSAGES:
                return reject(413, "This conversation is too long; start a new one.")

            # One line per question, answer and error, tied together by the conversation id.
            who = {"persona": persona, "ip": ip, "chat": payload.get("id")}
            log_event(
                "chat_question",
                {**who, "turn": len(messages), "question": clip(last_user_text(messages))},
            )

            def answered(result: Any) -> None:
                duration = round((time.monotonic() - started) * 1000)
                log_event("chat_answer", {**who, "duration_ms": duration, **run_summary(result)})

            def cancelled(_cancelled: Any) -> None:
                duration = round((time.monotonic() - started) * 1000)
                log_event("chat_cancelled", {**who, "duration_ms": duration})

            response = await VercelAIAdapter.dispatch_request(
                request,
                agent=agent,
                sdk_version=7,
                usage_limits=USAGE_LIMITS,
                on_complete=answered,
                on_cancel=cancelled,
            )
            # Errors reach the reader as "error" chunks in the stream: log what they were shown.
            inner = getattr(response, "body_iterator", None)
            if inner is not None:

                async def watched() -> Any:
                    async for chunk in inner:
                        for error in stream_errors(chunk):
                            duration = round((time.monotonic() - started) * 1000)
                            log_event(
                                "chat_error", {**who, "duration_ms": duration, "error": error}
                            )
                        yield chunk

                response.body_iterator = watched()  # type: ignore[attr-defined]
            return response

    @server.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> Response:
        ready = library.ready.is_set() and library.error is None
        body: dict[str, Any] = {"status": "ok" if ready else "loading", "service": name}
        if ready:
            body["sections"] = len(library().sections)
        if library.error:
            body.update(status="error", error=str(library.error)[:200])
        return JSONResponse(body, status_code=200 if not library.error else 503)

    host = urlparse(public).netloc
    security = TransportSecuritySettings(
        allowed_hosts=[host, "localhost:*", "127.0.0.1:*"],
        allowed_origins=[public, "http://localhost:*", "http://127.0.0.1:*"],
    )
    app: ASGIApp = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=security,  # noqa: S104
    )

    origins = [
        o.strip() for o in os.environ.get("ATHENAEUM_CORS_ORIGINS", "").split(",") if o.strip()
    ]
    if origins:
        app = CORSMiddleware(
            app,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["content-type", "authorization", "mcp-protocol-version"],
            max_age=3600,
        )

    if os.environ.get("ATHENAEUM_LEGACY_API") == "1":
        app = LegacyFallback(app, library)
    return app


NEW_PATHS = (
    "/mcp",
    "/api/",
    "/authorize",
    "/callback",
    "/token",
    "/register",
    "/.well-known/",
    "/health",
)


class LegacyFallback:
    """Send the new paths to the new app and everything else (/search, /chat, /personas, ...) to the
    2025 REST API, so pages built on it keep working until they move to /api/chat."""

    def __init__(self, app: ASGIApp, library: LibraryLoader):
        self.app = app
        self.library = library
        self._legacy: ASGIApp | None = None

    def legacy(self) -> ASGIApp:
        if self._legacy is None:
            # The old API reads its index from a folder: the one the library loaded (or downloaded).
            os.environ.setdefault("ATHENAEUM_INDEX_DIR", str(self.library().index_dir))
            from athenaeum.api_server import app as legacy_app

            self._legacy = legacy_app
        return self._legacy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "") if scope["type"] in ("http", "websocket") else ""
        if scope["type"] == "lifespan" or path.startswith(NEW_PATHS):
            await self.app(scope, receive, send)
        else:
            await self.legacy()(scope, receive, send)
