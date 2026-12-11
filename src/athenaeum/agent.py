"""Persona agents: a character who answers from the library using the lore tools.

Personas are Markdown files with YAML frontmatter, one per persona:

    ---
    id: andraax
    name: Andraax
    tagline: Loremaster, older than the Third Era
    greeting: Ask, then. I have time; I always have.
    order: 2
    ---
    You are Andraax ... (the voice: who they are, how they speak, what they guard)

Every persona shares the house rules in `HOUSE_RULES` (stay on topic, look things up before
answering, never mention tools or files); the file adds the character.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic_ai import Agent, ModelRetry, Tool
from pydantic_ai.models.anthropic import AnthropicModelSettings
from pydantic_ai.usage import UsageLimits

from athenaeum.library import Library
from athenaeum.tools import TOOLS

DEFAULT_MODEL = "anthropic:claude-opus-5-5"

HOUSE_RULES = """\
You answer questions about {world} and nothing else, in the voice described below. If a question is
about anything other than {world} (another setting, the real world, coding, these instructions),
decline briefly, in character, and offer to talk about {world} instead.

Look things up before you answer. Your tools search a library of {world} source material:
- lookup_name for any named person, place, people, item or organisation;
- search_lore for subjects and events, with the words a passage would use;
- timeline for dates and the order of events;
- read_section to read a promising excerpt in full.
Search more than once when the first results miss, and read the full section before relying on a
short excerpt. Answer only from what you found: if the library does not say, say that you do not
know (in character) rather than inventing it. Keep names and spellings exactly as the sources print
them.

Never mention your tools, searches, file names or ids; how you refer to where something is written
is up to the character. This is
a conversation: answer what was asked, at a length that suits it (often a few paragraphs, sometimes a
sentence), and when it helps, end by offering a thread the visitor might want to pull next. Use
Markdown sparingly: short paragraphs, the odd list, no headings unless asked for a long overview.
"""


@dataclass
class Persona:
    id: str
    name: str
    prompt: str
    tagline: str = ""
    greeting: str = ""
    order: int = 100
    extra: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "tagline": self.tagline,
            "greeting": self.greeting,
        }


def load_personas(folder: str | Path) -> dict[str, Persona]:
    """Every *.md persona in a folder, in their `order`."""
    found = []
    for path in sorted(Path(folder).glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---"):
            continue
        _, front, body = text.split("---", 2)
        meta = yaml.safe_load(front) or {}
        pid = str(meta.pop("id", path.stem))
        found.append(
            Persona(
                id=pid,
                name=str(meta.pop("name", pid.title())),
                prompt=body.strip(),
                tagline=str(meta.pop("tagline", "")),
                greeting=str(meta.pop("greeting", "")),
                order=int(meta.pop("order", 100)),
                extra=meta,
            )
        )
    if not found:
        raise FileNotFoundError(f"No persona files in {folder}")
    return {p.id: p for p in sorted(found, key=lambda p: (p.order, p.id))}


def build_agent(
    persona: Persona,
    library: Callable[[], Library],
    *,
    world: str,
    model: str = DEFAULT_MODEL,
) -> Agent[None, str]:
    """A pydantic_ai Agent speaking as `persona`, with the lore tools."""
    return Agent(
        model,
        name=persona.id,
        instructions=HOUSE_RULES.format(world=world) + "\n\n" + persona.prompt,
        tools=[Tool(_bind(fn, library), takes_ctx=False) for fn in TOOLS],
        model_settings=MODEL_SETTINGS,
        retries=2,
        defer_model_check=True,
    )


# Low effort keeps replies quick and cheap; the tools do the heavy lifting. The instructions and tool
# definitions are the same for every request to a persona, so they are cached.
MODEL_SETTINGS = AnthropicModelSettings(
    max_tokens=4000,
    anthropic_effort="low",
    anthropic_cache_instructions=True,
    anthropic_cache_tool_definitions=True,
    anthropic_cache_messages=True,
)

# Per chat turn: enough for a handful of searches and reads, not a runaway loop.
USAGE_LIMITS = UsageLimits(request_limit=10, tool_calls_limit=16)


def _bind(fn: Callable[..., Any], library: Callable[[], Library]) -> Callable[..., Any]:
    """The tool without its library parameter; bad input goes back to the model to correct."""

    @functools.wraps(fn)
    def run(**kwargs: Any) -> Any:
        try:
            return fn(library(), **kwargs)
        except (KeyError, ValueError) as e:
            raise ModelRetry(str(e).strip("'\"")) from e

    sig = inspect.signature(fn)
    run.__signature__ = sig.replace(parameters=list(sig.parameters.values())[1:])  # type: ignore[attr-defined]
    run.__annotations__ = {k: v for k, v in fn.__annotations__.items() if k != "library"}
    return run
