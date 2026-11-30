"""Settings, read once from the environment (all variables prefixed BWS_)."""

from __future__ import annotations

import base64
import logging
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

log = logging.getLogger(__name__)

AdminAuth = Literal["oidc", "password", "off"]

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _master_key(value: str) -> bytes | None:
    if not value:
        return None
    try:
        key = base64.b64decode(value, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:  # noqa: PLR2004 - AES-256
        raise ValueError("BWS_MASTER_KEY must be 32 random bytes in base64")
    return key


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    host: str
    port: int
    # Where users and agents reach the service, e.g. https://bwsessions.example.com.
    # Used for OIDC redirects, MCP URLs shown in the UI, and Origin checks.
    public_url: str
    secret_key: str
    oidc_issuer: str | None
    oidc_client_id: str | None
    oidc_client_secret: str | None
    admin_emails: frozenset[str]
    admin_password: str | None
    # Local testing only: no admin sign-in. Refused unless bound to loopback.
    admin_auth_off: bool
    novnc_dir: Path | None
    chromium_sandbox: bool
    timezone: str
    locale: str
    # Keep-alive: a health check at a random point in this window (minutes).
    health_min_minutes: float = 20
    health_max_minutes: float = 40
    # Seals the site passwords that the owner types (secret_box.py). Only the environment
    # holds it, so the database alone does not give a password. None: no saved passwords.
    master_key: bytes | None = field(default=None, repr=False)

    @property
    def admin_auth(self) -> AdminAuth | None:
        """How admins sign in; None disables the admin UI entirely."""
        if self.admin_auth_off:
            return "off"
        if self.oidc_issuer and self.oidc_client_id and self.admin_emails:
            return "oidc"
        if self.admin_password:
            return "password"
        return None

    @property
    def public_origin(self) -> str:
        p = urlparse(self.public_url)
        return f"{p.scheme}://{p.netloc}"

    @property
    def public_host(self) -> str:
        return urlparse(self.public_url).netloc

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        port = int(env.get("BWS_PORT", "8080"))
        public_url = env.get("BWS_PUBLIC_URL", f"http://localhost:{port}").rstrip("/")

        secret_key = env.get("BWS_SECRET_KEY", "")
        if not secret_key:
            # Admin logins then last until the next restart, which is safe, just annoying.
            log.warning(
                "BWS_SECRET_KEY not set; using a random key (admin logins reset on restart)"
            )
            secret_key = secrets.token_urlsafe(48)
        elif len(secret_key) < 32:
            raise ValueError("BWS_SECRET_KEY must be at least 32 characters")

        admin_password = env.get("BWS_ADMIN_PASSWORD") or None
        if admin_password is not None and len(admin_password) < 16:
            raise ValueError("BWS_ADMIN_PASSWORD must be at least 16 characters")

        host = env.get("BWS_HOST", "0.0.0.0")  # noqa: S104 - container default
        admin_auth_off = _bool(env.get("BWS_ADMIN_AUTH_OFF"), False)
        if admin_auth_off and host not in LOOPBACK_HOSTS:
            raise ValueError(
                "BWS_ADMIN_AUTH_OFF needs BWS_HOST=127.0.0.1: an admin UI without sign-in "
                "must not be reachable from other machines"
            )

        novnc = env.get("BWS_NOVNC_DIR")
        return cls(
            data_dir=Path(env.get("BWS_DATA_DIR", "/data")).resolve(),
            host=host,
            port=port,
            public_url=public_url,
            secret_key=secret_key,
            oidc_issuer=(env.get("BWS_OIDC_ISSUER") or "").rstrip("/") or None,
            oidc_client_id=env.get("BWS_OIDC_CLIENT_ID") or None,
            oidc_client_secret=env.get("BWS_OIDC_CLIENT_SECRET") or None,
            admin_emails=frozenset(
                e.strip().lower() for e in env.get("BWS_ADMIN_EMAILS", "").split(",") if e.strip()
            ),
            admin_password=admin_password,
            admin_auth_off=admin_auth_off,
            novnc_dir=Path(novnc) if novnc else None,
            # Off by default like Playwright itself: the sandbox needs user namespaces,
            # which most container runtimes deny. Turn on where the runtime allows it.
            chromium_sandbox=_bool(env.get("BWS_CHROMIUM_SANDBOX"), False),
            timezone=env.get("BWS_TIMEZONE", "Europe/Madrid"),
            locale=env.get("BWS_LOCALE", "es-ES"),
            health_min_minutes=float(env.get("BWS_HEALTH_MIN_MINUTES", "20")),
            health_max_minutes=float(env.get("BWS_HEALTH_MAX_MINUTES", "40")),
            master_key=_master_key(env.get("BWS_MASTER_KEY", "")),
        )
