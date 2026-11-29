"""Admin sign-in: OpenID Connect (authorization code + PKCE), or a password for
setups without an identity provider. Either way the result is the same: an
email in a signed session cookie, checked on every admin request."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable, MutableMapping
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from .config import Settings

SESSION_MAX_AGE_S = 12 * 3600
ID_TOKEN_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "EdDSA"]


class AuthError(Exception):
    pass


def current_user(session: MutableMapping[str, Any]) -> str | None:
    user = session.get("user")
    login_at = session.get("login_at", 0)
    if not user or time.time() - login_at > SESSION_MAX_AGE_S:
        return None
    return user


def sign_in(session: MutableMapping[str, Any], email: str) -> None:
    # A fresh session on login: nothing set before authentication survives it.
    session.clear()
    session["user"] = email
    session["login_at"] = time.time()
    session["csrf"] = secrets.token_urlsafe(32)


def csrf_token(session: MutableMapping[str, Any]) -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def csrf_ok(session: MutableMapping[str, Any], submitted: str | None) -> bool:
    expected = session.get("csrf")
    if not expected or not submitted:
        return False
    return hmac.compare_digest(str(expected), submitted)


def password_ok(settings: Settings, submitted: str) -> bool:
    assert settings.admin_password is not None
    return hmac.compare_digest(settings.admin_password.encode(), submitted.encode())


def safe_next(value: str | None) -> str:
    """Only redirect back into the admin UI after login."""
    if value and value.startswith("/admin") and not value.startswith("//") and "\\" not in value:
        return value
    return "/admin"


KeyResolver = Callable[[str], Any]


class OidcClient:
    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient | None = None,
        key_resolver: KeyResolver | None = None,
    ) -> None:
        assert settings.oidc_issuer and settings.oidc_client_id
        self.settings = settings
        self.client_id: str = settings.oidc_client_id
        self._http = http or httpx.AsyncClient(timeout=15)
        self._metadata: dict[str, Any] | None = None
        self._key_resolver = key_resolver
        self.redirect_uri = f"{settings.public_url}/admin/callback"

    async def metadata(self) -> dict[str, Any]:
        if self._metadata is None:
            url = f"{self.settings.oidc_issuer}/.well-known/openid-configuration"
            resp = await self._http.get(url)
            resp.raise_for_status()
            meta = resp.json()
            if meta.get("issuer", "").rstrip("/") != self.settings.oidc_issuer:
                raise AuthError("OIDC discovery returned a different issuer")
            self._metadata = meta
            return meta
        return self._metadata

    async def _signing_key(self, id_token: str) -> Any:
        if self._key_resolver is None:
            jwks = jwt.PyJWKClient((await self.metadata())["jwks_uri"], cache_keys=True)
            self._key_resolver = lambda token: jwks.get_signing_key_from_jwt(token).key
        # PyJWKClient fetches with urllib, so keep it off the event loop.
        return await asyncio.to_thread(self._key_resolver, id_token)

    async def start(self, session: MutableMapping[str, Any], next_path: str) -> str:
        meta = await self.metadata()
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        flow = {
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
            "verifier": verifier,
            "next": safe_next(next_path),
            "started": time.time(),
        }
        session["oidc"] = flow
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": "openid email profile",
            "state": flow["state"],
            "nonce": flow["nonce"],
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{meta['authorization_endpoint']}?{urlencode(params)}"

    async def finish(
        self, session: MutableMapping[str, Any], params: MutableMapping[str, str]
    ) -> tuple[str, str]:
        """Complete the login; returns (email, next path). Raises AuthError."""
        flow = session.pop("oidc", None)
        if not flow or time.time() - flow["started"] > 600:
            raise AuthError("Login expired. Start again.")
        if "error" in params:
            raise AuthError("The identity provider refused the login.")
        if not hmac.compare_digest(flow["state"], params.get("state", "")):
            raise AuthError("Login state mismatch. Start again.")
        code = params.get("code")
        if not code:
            raise AuthError("No authorization code returned.")

        meta = await self.metadata()
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": flow["verifier"],
            "client_id": self.client_id,
        }
        if self.settings.oidc_client_secret:
            # client_secret_basic, the default every provider supports.
            auth = (self.client_id, self.settings.oidc_client_secret)
            resp = await self._http.post(meta["token_endpoint"], data=data, auth=auth)
        else:
            # Public client: PKCE alone.
            resp = await self._http.post(meta["token_endpoint"], data=data)
        if resp.status_code != 200:
            raise AuthError("The identity provider rejected the token request.")
        id_token = resp.json().get("id_token")
        if not id_token:
            raise AuthError("No ID token returned.")

        try:
            claims = jwt.decode(
                id_token,
                await self._signing_key(id_token),
                algorithms=ID_TOKEN_ALGORITHMS,
                audience=self.client_id,
                issuer=meta["issuer"],
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as e:
            raise AuthError("The ID token is not valid.") from e
        if not hmac.compare_digest(claims.get("nonce", ""), flow["nonce"]):
            raise AuthError("Login nonce mismatch.")
        email = str(claims.get("email", "")).lower()
        if not email or claims.get("email_verified") is False:
            raise AuthError("The identity provider did not return a verified email.")
        if email not in self.settings.admin_emails:
            raise AuthError(f"{email} is not allowed to manage browser sessions.")
        return email, flow["next"]
