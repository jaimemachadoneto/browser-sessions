import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from browser_sessions.auth import AuthError, OidcClient

from .conftest import make_settings

pytestmark = pytest.mark.anyio

ISSUER = "https://idp.test"
CLIENT_ID = "browser-sessions"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_client(tmp_path: Path, claims: dict[str, Any]) -> OidcClient:
    settings = make_settings(
        tmp_path,
        BWS_OIDC_ISSUER=ISSUER,
        BWS_OIDC_CLIENT_ID=CLIENT_ID,
        BWS_OIDC_CLIENT_SECRET="secret",
        BWS_ADMIN_EMAILS="me@example.com",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "jwks_uri": f"{ISSUER}/jwks",
            })  # fmt: skip
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            assert body["code"] == ["the-code"] and body["code_verifier"]
            token = jwt.encode(claims, KEY, algorithm="RS256")
            return httpx.Response(200, json={"id_token": token})
        return httpx.Response(404)

    return OidcClient(
        settings,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        key_resolver=lambda _token: KEY.public_key(),
    )


def base_claims(nonce: str) -> dict[str, Any]:
    now = int(time.time())
    return {
        "iss": ISSUER, "aud": CLIENT_ID, "sub": "1", "iat": now, "exp": now + 300,
        "nonce": nonce, "email": "me@example.com", "email_verified": True,
    }  # fmt: skip


async def run_flow(tmp_path: Path, **claim_overrides: Any) -> tuple[str, str]:
    session: dict[str, Any] = {}
    # The nonce is only known after start(), so build the client lazily.
    probe = make_client(tmp_path, {})
    url = await probe.start(session, "/admin/sessions/mail")
    q = parse_qs(urlparse(url).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"]
    claims = {**base_claims(q["nonce"][0]), **claim_overrides}
    client = make_client(tmp_path, claims)
    return await client.finish(session, {"state": q["state"][0], "code": "the-code"})


async def test_valid_login(tmp_path: Path) -> None:
    email, next_path = await run_flow(tmp_path)
    assert email == "me@example.com" and next_path == "/admin/sessions/mail"


@pytest.mark.parametrize(
    "overrides",
    [
        {"email": "someone@else.com"},
        {"email_verified": False},
        {"nonce": "replayed"},
        {"aud": "another-app"},
        {"iss": "https://evil.test"},
        {"exp": int(time.time()) - 10},
    ],
)
async def test_rejected_logins(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with pytest.raises(AuthError):
        await run_flow(tmp_path, **overrides)


async def test_state_mismatch(tmp_path: Path) -> None:
    session: dict[str, Any] = {}
    client = make_client(tmp_path, {})
    await client.start(session, "/admin")
    with pytest.raises(AuthError):
        await client.finish(session, {"state": "forged", "code": "the-code"})
