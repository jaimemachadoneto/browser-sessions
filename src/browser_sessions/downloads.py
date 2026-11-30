"""One-time download links for the files that tools get from a site.

The random token in the link is the key. An agent downloads the file with a plain GET
request and sends no bearer token. A link works one time, for one session, for a short
time. The files stay in memory, so a restart removes all links.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from .drivers.base import FileDownload

log = logging.getLogger(__name__)

TTL_S = 600
# Unused links keep their files in memory, and each file can be 20 MB (MAX_FILE in
# portal.py). A session keeps this number of links at most, so that one session
# cannot remove the links of another session.
MAX_LINKS = 5


def owner(name: str, created_at: float) -> str:
    """The owner of a link: a session with this name and this creation time. A new session
    with the name of a deleted session must not get the links of the deleted session."""
    return f"{name}@{created_at!r}"


@dataclass(frozen=True)
class _Link:
    session: str
    file: FileDownload
    expires_at: float


class Downloads:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._links: dict[str, _Link] = {}
        self._clock = clock

    def put(self, session: str, file: FileDownload) -> str:
        self._drop_expired()
        mine = [t for t, link in self._links.items() if link.session == session]
        for token in mine[: max(0, len(mine) - MAX_LINKS + 1)]:  # the oldest first
            del self._links[token]
            log.info("%s: removed the oldest download link, because a new link came", session)
        token = secrets.token_urlsafe(32)
        self._links[token] = _Link(session, file, self._clock() + TTL_S)
        return token

    def take(self, session: str, token: str) -> FileDownload | None:
        """Return the file and remove the link, or None for a link that is not valid."""
        self._drop_expired()
        link = self._links.get(token)
        if link is None or not secrets.compare_digest(link.session, session):
            return None
        del self._links[token]
        return link.file

    def _drop_expired(self) -> None:
        now = self._clock()
        for token in [t for t, link in self._links.items() if link.expires_at <= now]:
            del self._links[token]
