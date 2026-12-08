"""MCP server over a Library: the lore tools for Claude, ChatGPT and other MCP clients.

    server = create_server(get_library, name="nomikos", instructions="...")

`library` is a zero-argument callable so the index can load lazily (or in the background) and the
server still starts at once.
"""

from __future__ import annotations

import functools
import inspect
import logging
import time
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from athenaeum.library import Library
from athenaeum.tools import TOOLS

log = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def create_server(
    library: Callable[[], Library],
    *,
    name: str,
    instructions: str,
    on_call: Callable[[dict[str, Any]], None] | None = None,
    **mcp_kwargs: Any,
) -> MCPServer:
    """An MCPServer offering the lore tools. `on_call` receives one record per tool call
    (tool, args, status, duration_ms, error)."""
    server = MCPServer(name=name, instructions=instructions, **mcp_kwargs)
    for fn in TOOLS:
        server.tool(name=fn.__name__, annotations=READ_ONLY)(_bind(fn, library, on_call))
    return server


def _bind(
    fn: Callable[..., Any],
    library: Callable[[], Library],
    on_call: Callable[[dict[str, Any]], None] | None,
) -> Callable[..., Any]:
    """The tool without its first (library) parameter, with bad input turned into a readable error."""

    @functools.wraps(fn)
    def run(**kwargs: Any) -> Any:
        started = time.monotonic()
        record: dict[str, Any] = {"tool": fn.__name__, "args": kwargs, "status": "ok"}
        try:
            return fn(library(), **kwargs)
        except (KeyError, ValueError) as e:
            record.update(status="bad_input", error=str(e).strip("'\"")[:300])
            raise ToolError(record["error"]) from e
        except Exception as e:
            record.update(status="error", error=f"{type(e).__name__}: {e}"[:300])
            raise
        finally:
            record["duration_ms"] = round((time.monotonic() - started) * 1000)
            if on_call:
                try:
                    on_call(record)
                except Exception:
                    log.exception("usage record failed")

    sig = inspect.signature(fn)
    run.__signature__ = sig.replace(parameters=list(sig.parameters.values())[1:])  # type: ignore[attr-defined]
    run.__annotations__ = {k: v for k, v in fn.__annotations__.items() if k != "library"}
    return run
