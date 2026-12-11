"""Tests for the pieces of the MCP / persona service that need no index or model."""

import time
from pathlib import Path

import pytest

from athenaeum.agent import HOUSE_RULES, load_personas
from athenaeum.auth import CognitoConfig, LoginRelay, allowed_callback
from athenaeum.library import YEAR, Section, fold
from athenaeum.server import RateLimit


def test_fold_ignores_case_and_diacritics() -> None:
    assert fold("Dænkú") == fold("daenku") == "daenku"
    assert fold("Môg-dûrek") == "mog-durek"
    assert fold("Essænce") == "essaence"


def test_section_body_drops_heading_and_breadcrumb() -> None:
    s = Section(
        id="1",
        path="a.md",
        heading="A > B",
        title="B",
        parent_path="/A/",
        text="### B\n[A > B]\n\nThe text.",
    )
    assert s.body == "The text."
    assert s.brief()["text"] == "The text."


@pytest.mark.parametrize(
    ("text", "first", "last"),
    [
        ("### 6050\n[Timeline > Third Era > 6050]\n", "6050", None),
        ("### c. 4950 – 6825\n[Timeline > Second Era > 4950 – 6825]\n", "4950", "6825"),
        ("### Year 3293\n[Timeline > Year 3293]\n", "3293", None),
    ],
)
def test_year_pattern(text: str, first: str, last: str | None) -> None:
    m = YEAR.search(text)
    assert m is not None
    assert (m.group(1), m.group(2)) == (first, last)


def test_load_personas(tmp_path: Path) -> None:
    (tmp_path / "b.md").write_text("---\nid: bard\nname: The Bard\norder: 2\n---\nSings.\n")
    (tmp_path / "s.md").write_text(
        "---\nid: sage\nname: Sage\norder: 1\ngreeting: Hi\n---\nKnows.\n"
    )
    (tmp_path / "notes.md").write_text("no frontmatter here\n")
    personas = load_personas(tmp_path)
    assert list(personas) == ["sage", "bard"]
    assert personas["sage"].public() == {
        "id": "sage",
        "name": "Sage",
        "tagline": "",
        "greeting": "Hi",
    }
    assert personas["bard"].prompt == "Sings."


def test_house_rules_take_the_world() -> None:
    assert "about Kulthea and nothing else" in HOUSE_RULES.format(world="Kulthea")


def test_allowed_callbacks() -> None:
    assert allowed_callback("https://claude.ai/api/mcp/auth_callback")
    assert allowed_callback("https://chatgpt.com/connector/oauth/abc123")
    assert allowed_callback("http://localhost:53123/callback")
    assert not allowed_callback("https://evil.example/callback")
    assert not allowed_callback("http://localhost.evil.example/callback")


def relay() -> LoginRelay:
    config = CognitoConfig(
        issuer="https://issuer",
        client_id="cid",
        domain="https://login",
        invites="/x",
        state_key=b"k",
    )
    return LoginRelay(config, "https://api.example.com/")


def test_relay_state_round_trip_and_tamper() -> None:
    r = relay()
    state = r.relay_state("https://claude.ai/api/mcp/auth_callback", "client-state")
    assert r.read_relay_state(state) == {
        "r": "https://claude.ai/api/mcp/auth_callback",
        "s": "client-state",
    }
    ident, exp, sig = state.split(".")
    assert r.read_relay_state(f"{ident}.{int(exp) + 1}.{sig}") is None
    assert r.read_relay_state("garbage") is None
    other = LoginRelay(CognitoConfig("i", "c", "d", "/x", b"other"), "https://api.example.com")
    assert other.read_relay_state(state) is None


def test_relay_state_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    r = relay()
    state = r.relay_state("http://localhost:1/cb", None)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    assert r.read_relay_state(state) is None


def test_metadata_points_at_this_server() -> None:
    m = relay().metadata()
    assert m["authorization_endpoint"] == "https://api.example.com/authorize"
    assert m["registration_endpoint"] == "https://api.example.com/register"
    assert m["code_challenge_methods_supported"] == ["S256"]


def test_rate_limit() -> None:
    limit = RateLimit(per_hour=2)
    assert limit.allow("a") and limit.allow("a")
    assert not limit.allow("a")
    assert limit.allow("b")
