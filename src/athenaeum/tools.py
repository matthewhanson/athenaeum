"""The lore tools, written once and offered both over MCP and to the persona agents.

Each function takes the Library first, then the tool's own arguments; the docstrings are what the
model sees as tool descriptions, so they say when to use each tool, not how it works.
"""

from __future__ import annotations

from typing import Any

from athenaeum.library import Library


def search_lore(library: Library, query: str, limit: int = 8) -> dict[str, Any]:
    """Search the library by meaning and by exact words. Start here for any question.

    Write the query as the words a passage on the subject would use ("founding of the College of
    Loremasters"), not as a question. Results are section excerpts; call read_section with an id
    for the whole text. Run several searches with different wording when the first misses.

    Args:
        query: What to look for: names, places, events, subjects.
        limit: How many sections to return (1-20).
    """
    return {"query": query, "results": library.search(query, limit)}


def read_section(library: Library, id: str) -> dict[str, Any]:
    """Read one section in full, with the ids of its subsections and of the sections before and
    after it. Use it when an excerpt from search_lore, lookup_name or timeline looks relevant.

    Args:
        id: A section id from another tool's results.
    """
    return library.read_section(id)


def lookup_name(library: Library, name: str, limit: int = 10) -> dict[str, Any]:
    """Find every section that mentions a name (a person, place, people, item, organisation).
    Spelling of accents is ignored: "Daenku" finds "Dænkú". Sections titled with the name come
    first, then the ones that mention it most. Better than search_lore for "who/what is X".

    Args:
        name: The name, or a distinctive part of it.
        limit: How many sections to return (1-25).
    """
    return library.lookup_name(name, limit)


def timeline(
    library: Library, start_year: int | None = None, end_year: int | None = None, limit: int = 25
) -> dict[str, Any]:
    """Dated timeline entries between two years, in order. Use it for "what happened when"
    questions and to place events relative to each other.

    Years are counted within an era (Second Era and Third Era both start at year 1); each entry's
    heading names its era, so check it before comparing years from different eras.

    Args:
        start_year: First year to include (omit for the earliest).
        end_year: Last year to include (omit for the latest).
        limit: How many entries to return (1-60).
    """
    return {"entries": library.timeline(start_year, end_year, limit)}


TOOLS = (search_lore, read_section, lookup_name, timeline)
