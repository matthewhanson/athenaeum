"""Sign-in for the MCP endpoint: Cognito access tokens plus an invite list, behind the OAuth
endpoints MCP clients expect.

Cognito does the real work (Google sign-in, tokens) but publishes no dynamic client registration and
needs every client's exact callback URL, so this server fronts it: /register hands out the one public
Cognito client, and /authorize, /callback and /token relay the login through our own /callback.
Ported from life-atlas (`lifeatlas.remote`), where it runs with Claude and ChatGPT.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import anyio
import jwt
from mcp.server.auth.provider import AccessToken
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response

log = logging.getLogger(__name__)

# Where MCP clients may ask to be sent back after login. Cognito only ever sees our own /callback.
CALLBACKS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
}
CALLBACK_PREFIXES = (
    "https://chatgpt.com/connector/oauth/",  # ChatGPT: one callback per connector
    "http://localhost:",  # Claude Code and other local clients
    "http://127.0.0.1:",
)
SCOPES = ("openid", "email", "profile")
LOGIN_MINUTES = 15  # how long a login may take between /authorize and /callback


@dataclass
class CognitoConfig:
    issuer: str  # https://cognito-idp.<region>.amazonaws.com/<pool id>
    client_id: str
    domain: str  # https://<prefix>.auth.<region>.amazoncognito.com
    invites: str  # SSM StringList parameter of allowed emails
    state_key: bytes  # HMAC key for the login relay state


def allowed_callback(uri: str) -> bool:
    return uri in CALLBACKS or uri.startswith(CALLBACK_PREFIXES)


class InviteList:
    """Emails allowed in, from SSM; re-read at most once a minute. Fails closed: if it has never
    been read successfully, nobody is invited."""

    def __init__(self, name: str, ttl: float = 60):
        self.name, self.ttl = name, ttl
        self.emails: set[str] | None = None
        self.read_at = 0.0

    def __contains__(self, email: object) -> bool:
        if self.emails is None or time.time() - self.read_at > self.ttl:
            try:
                import boto3

                value = boto3.client("ssm").get_parameter(Name=self.name)["Parameter"]["Value"]
                self.emails = {e.strip().lower() for e in value.split(",") if e.strip()}
                self.read_at = time.time()
            except Exception:
                log.exception("could not read invite list %s", self.name)
        return isinstance(email, str) and email.lower() in (self.emails or set())


class CognitoVerifier:
    """Validates Cognito access tokens (signature, issuer, expiry, token_use, client) and requires
    the signed-in email to be on the invite list. Access tokens carry no email, so it is looked up
    once per user via Cognito's userInfo endpoint and cached for 5 minutes."""

    def __init__(self, config: CognitoConfig):
        self.config = config
        self.invites = InviteList(config.invites)
        self.jwks = jwt.PyJWKClient(f"{config.issuer}/.well-known/jwks.json", cache_keys=True)
        self.emails: dict[str, tuple[str, float]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        return await anyio.to_thread.run_sync(self._verify, token)

    def _verify(self, token: str) -> AccessToken | None:
        try:
            key = self.jwks.get_signing_key_from_jwt(token).key
            c = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self.config.issuer,
                options={"verify_aud": False, "require": ["exp", "iat", "sub"]},
            )
        except jwt.PyJWTError as e:
            log.info("token rejected: %s", e)
            return None
        if c.get("token_use") != "access" or c.get("client_id") != self.config.client_id:
            log.info("token rejected: wrong token_use/client")
            return None
        email = self._email(token, c["sub"])
        if not email or email not in self.invites:
            log.warning("not invited: %s", email)
            return None
        return AccessToken(
            token=token,
            client_id=c["client_id"],
            scopes=c.get("scope", "").split(),
            expires_at=c["exp"],
            subject=c["sub"],
            claims={"iss": c["iss"], "email": email},
        )

    def _email(self, token: str, sub: str) -> str | None:
        hit = self.emails.get(sub)
        if hit and time.time() - hit[1] < 300:
            return hit[0]
        req = urllib.request.Request(
            f"{self.config.domain}/oauth2/userInfo", headers={"Authorization": f"Bearer {token}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310  # nosec B310 (fixed https URL)
                email = (json.load(r).get("email") or "").lower()
        except urllib.error.URLError as e:
            log.info("userInfo failed: %s", e)
            return None
        self.emails[sub] = (email, time.time())
        return email


class LoginRelay:
    """The OAuth endpoints MCP clients call, relaying to Cognito."""

    def __init__(self, config: CognitoConfig, public_url: str):
        self.config = config
        self.public = public_url.rstrip("/")

    # ------------------------------------------------------------ relay state

    def _sig(self, ident: str, exp: int) -> str:
        mac = hmac.new(self.config.state_key, f"o:{ident}:{exp}".encode(), hashlib.sha256)
        return base64.urlsafe_b64encode(mac.digest()[:18]).decode()

    def relay_state(self, redirect_uri: str, state: str | None) -> str:
        """Cognito's `state` for a login: the client's redirect URI and state, signed so /callback
        can only send the code back where /authorize allowed."""
        raw = json.dumps({"r": redirect_uri, "s": state}).encode()
        ident = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        exp = int(time.time()) + LOGIN_MINUTES * 60
        return f"{ident}.{exp}.{self._sig(ident, exp)}"

    def read_relay_state(self, value: str) -> dict[str, Any] | None:
        try:
            ident, exp, sig = value.split(".")
            if int(exp) < time.time() or not hmac.compare_digest(sig, self._sig(ident, int(exp))):
                return None
            data = json.loads(base64.urlsafe_b64decode(ident + "=" * (-len(ident) % 4)))
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------ endpoints

    def metadata(self) -> dict[str, Any]:
        """RFC 8414 metadata naming this server as the authorization server."""
        return {
            "issuer": self.public,
            "authorization_endpoint": f"{self.public}/authorize",
            "token_endpoint": f"{self.public}/token",
            "revocation_endpoint": f"{self.config.domain}/oauth2/revoke",
            "registration_endpoint": f"{self.public}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(SCOPES),
        }

    async def as_metadata(self, _request: Request) -> Response:
        return JSONResponse(self.metadata())

    async def register(self, request: Request) -> Response:
        """Dynamic client registration (RFC 7591) shim: every client gets the same public Cognito
        client, as long as its redirect URIs are allowed."""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
        uris = body.get("redirect_uris") or []
        bad = [u for u in uris if not allowed_callback(u)]
        if not uris or bad:
            log.warning("registration refused, redirect_uris not allowed: %s", bad or uris)
            return JSONResponse(
                {
                    "error": "invalid_redirect_uri",
                    "error_description": f"redirect URIs not allowed: {bad or uris}",
                },
                status_code=400,
            )
        log.info("registered client %s, redirect_uris %s", body.get("client_name"), uris)
        return JSONResponse(
            {
                "client_id": self.config.client_id,
                "client_id_issued_at": int(time.time()),
                "token_endpoint_auth_method": "none",  # nosec B105 (OAuth method name)
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "redirect_uris": uris,
                "client_name": body.get("client_name"),
                "scope": " ".join(SCOPES),
            },
            status_code=201,
        )

    async def authorize(self, request: Request) -> Response:
        """Start a login at Cognito with our /callback in place of the client's redirect URI."""
        q = request.query_params
        redirect_uri = q.get("redirect_uri", "")
        if not allowed_callback(redirect_uri):
            log.warning("authorize refused, redirect_uri not allowed: %s", redirect_uri)
            return PlainTextResponse("This app's sign-in callback is not allowed.", status_code=400)
        params = {
            k: q[k] for k in ("response_type", "code_challenge", "code_challenge_method") if k in q
        }
        scope = " ".join(x for x in q.get("scope", "").split() if x in SCOPES) or " ".join(SCOPES)
        params.update(
            client_id=self.config.client_id,
            redirect_uri=f"{self.public}/callback",
            state=self.relay_state(redirect_uri, q.get("state")),
            scope=scope,
        )
        return RedirectResponse(
            f"{self.config.domain}/oauth2/authorize?{urlencode(params)}", status_code=302
        )

    async def callback(self, request: Request) -> Response:
        """Cognito sends the login result here; pass it on to the client that started it."""
        q = request.query_params
        relay = self.read_relay_state(q.get("state", ""))
        if not relay or not allowed_callback(relay.get("r", "")):
            return PlainTextResponse(
                "This sign-in link has expired; start again from the app.", status_code=400
            )
        params = {k: q[k] for k in ("code", "error", "error_description") if k in q}
        if relay.get("s") is not None:
            params["state"] = relay["s"]
        sep = "&" if "?" in relay["r"] else "?"
        return RedirectResponse(f"{relay['r']}{sep}{urlencode(params)}", status_code=302)

    async def token(self, request: Request) -> Response:
        """Cognito's token endpoint, with the redirect URI it saw (our /callback) in the exchange."""
        form = {k: str(v) for k, v in (await request.form()).items()}
        if form.get("grant_type") == "authorization_code":
            if not allowed_callback(form.get("redirect_uri", "")):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            form["redirect_uri"] = f"{self.public}/callback"
        form["client_id"] = self.config.client_id  # the one public client (no secret)
        req = urllib.request.Request(
            f"{self.config.domain}/oauth2/token",
            data=urlencode(form).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

        def post() -> tuple[int, bytes]:
            try:
                with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310  # nosec B310 (fixed https URL)
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.read()

        status, body = await anyio.to_thread.run_sync(post)
        if status != 200:
            log.warning(
                "token exchange failed (%s, %s): %s", form.get("grant_type"), status, body[:300]
            )
        return Response(
            body,
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    def routes(self) -> dict[str, tuple[str, Any]]:
        """path -> (method, handler)"""
        return {
            "/.well-known/oauth-authorization-server": ("GET", self.as_metadata),
            "/register": ("POST", self.register),
            "/authorize": ("GET", self.authorize),
            "/callback": ("GET", self.callback),
            "/token": ("POST", self.token),
        }
