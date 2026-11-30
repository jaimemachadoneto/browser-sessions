"""Educamos: a school's parent portal and its Microsoft 365 mailbox, with one sign-in.

One browser profile holds two tabs. The portal tools work in the Educamos tab
(portal.py), the mail tools in the Outlook tab that Educamos opens (mail.py).
The overview here uses both.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..base import LoginRequired, LoginState, ToolError, tool, untrusted
from .common import host
from .mail import Mail
from .portal import (
    Portal,
    circular_line,
    incident_line,
    notice_line,
    paid,
    receipt_line,
    table_date,
)

log = logging.getLogger(__name__)

MAX_OVERVIEW_MAIL = 50
MAIL_CHECK_S = 20


class EducamosDriver(Portal, Mail):
    name = "educamos"
    title = "Educamos"
    description = (
        "A school's Educamos parent portal and its Microsoft 365 mailbox (Outlook on the "
        "web), with one sign-in."
    )
    # Each school has its own address (https://<school>.educamos.com/): set it as the
    # session's start page.
    default_start_url = "https://www.educamos.com/"
    can_sign_in = True

    async def sign_in(
        self, page: Page, username: str, password: str, count_try: Callable[[], None]
    ) -> None:
        """Sign in to each part that needs it: Educamos with the password, then the
        mailbox through the portal's own mail link (no password)."""
        if self.portal_tab(page) is None:
            raise ToolError("No Educamos page is open: the service signs in only from it.")
        if await self.portal_state(page) is not LoginState.LOGGED_IN:
            await self.sign_in_portal(page, username, password, count_try)
        if await self.mail_state(page) is not LoginState.LOGGED_IN:
            url = await self.mail_sign_in_url(page)
            if url is None:
                raise ToolError("The Educamos home page has no mail link.")
            await self.sign_in_mail(page, url)

    async def login_state(self, page: Page) -> LoginState:
        # Record the calls of the Outlook page from now on. Then the first mail tool seldom
        # needs a reload to get their headers.
        self.watch_mail_tabs(page)
        if self.portal_tab(page) is None:
            # A session that only has the mailbox open (its start page is Outlook).
            return await self.mail_state(page)
        portal = await self.portal_state(page)
        if portal is not LoginState.LOGGED_IN:
            return portal
        # The mailbox signs in apart from the portal: both must be signed in. A mailbox
        # that does not answer must not make a signed-in portal look broken.
        try:
            mail = await asyncio.wait_for(self.mail_state(page), MAIL_CHECK_S)
        except (TimeoutError, PlaywrightError):
            return portal
        return portal if mail is LoginState.UNKNOWN else mail

    @tool(
        "educamos_overview",
        "Give one digest of the school. It shows the new notices, circulars and incidents, "
        "and the unread mail, of the last 7 days (or of the number of days that you give). "
        "It also shows the authorizations that wait for an answer, the receipts to pay with "
        "the balance, and the lessons of the next school day. Each line has the id that a "
        "detailed tool takes (read_notice, read_circular, read_message). Call those tools only "
        "to read the full text. A section that fails tells why. The other sections still show.",
        {
            "type": "object",
            "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 60, "default": 7}},
            "additionalProperties": False,
        },
    )
    async def educamos_overview(self, page: Page, args: dict[str, Any]) -> str:
        days = int(args.get("days", 7))
        sections: tuple[tuple[str, Callable[[Page, date], Awaitable[list[str]]]], ...] = (
            ("Notices", self._new_notices),
            ("Circulars", self._new_circulars),
            ("Authorizations waiting for an answer", self._waiting_authorizations),
            ("Incidents", self._new_incidents),
            ("Receipts to pay", self._receipts_to_pay),
            ("Next school day", self._next_school_day),
            ("Unread mail", lambda p, since: self._unread_mail(p, days)),
        )
        since = await self._window_start(page, days)
        parts = []
        for title, section in sections:
            try:
                lines = await section(page, since)
            except LoginRequired:
                lines = ["unavailable: a sign-in is needed (ask the owner)"]
            except ToolError as e:
                lines = [f"unavailable: {e}"]
            except Exception:  # noqa: BLE001 - one broken section must not hide the others
                tab = self.portal_tab(page) or page
                log.exception("educamos: overview section %s failed on %s", title, host(tab.url))
                lines = ["unavailable: it failed unexpectedly"]
            parts.append(f"{title}:\n" + ("\n".join(lines) or "(nothing new)"))
        head = f"Educamos overview of the last {days} days (since {since}). "
        head += "Use the ids with the detailed tools to read the full text.\n"
        return head + untrusted("\n\n".join(parts))

    async def _window_start(self, page: Page, days: int) -> date:
        """The first day of the window, on the browser's clock."""
        tab = self.portal_tab(page) or page
        return date.fromisoformat(await self.today(tab)) - timedelta(days=days)

    async def _new_notices(self, page: Page, since: date) -> list[str]:
        tab = await self._portal(page)
        today = date.fromisoformat(await self.today(tab))
        months, day = [], since.replace(day=1)
        while day <= today and len(months) < 3:
            months.append((day.year, day.month))
            day = (day + timedelta(days=32)).replace(day=1)
        rows = [r for y, m in reversed(months) for r in await self.notices(tab, y, m)]
        return [notice_line(r) for r in rows
                if str(r.get("FechaInicioPublicacion"))[:10] >= since.isoformat()]  # fmt: skip

    async def _new_circulars(self, page: Page, since: date) -> list[str]:
        rows = await self.circulars(await self._portal(page))
        return [circular_line(r) for r in rows if str(r.get("Fecha"))[:10] >= since.isoformat()]

    async def _waiting_authorizations(self, page: Page, since: date) -> list[str]:
        (_, waiting), *_ = await self.authorizations(await self._portal(page))
        return [waiting] if waiting else []

    async def _new_incidents(self, page: Page, since: date) -> list[str]:
        rows, totals, _ = await self.incidents(await self._portal(page))
        new = [
            cells for cells in rows if (d := table_date(cells[0] if cells else "")) and d >= since
        ]
        return [incident_line(cells) for cells in new] + (
            [f"Year so far: {'; '.join(totals)}"] if new and totals else []
        )

    async def _receipts_to_pay(self, page: Page, since: date) -> list[str]:
        rows, balance = await self.receipts(await self._portal(page))
        lines = [receipt_line(r) for r in rows if not paid(r)]
        return lines + ([f"Balance: {balance}"] if balance else [])

    async def _next_school_day(self, page: Page, since: date) -> list[str]:
        tab = await self._portal(page)
        day = date.fromisoformat(await self.today(tab))
        weeks: dict[date, tuple[list[tuple[str, str]], list[str]]] = {}
        for _ in range(14):
            day += timedelta(days=1)
            monday = day - timedelta(days=day.weekday())
            if monday not in weeks:
                weeks[monday] = await self.week(tab, day.isoformat())
            lessons, holidays = weeks[monday]
            todays = [line for d, line in lessons if d == day.isoformat()]
            if todays and day.isoformat() not in holidays:
                return [f"{day.isoformat()} ({day:%a})", *(f"  {line}" for line in todays)]
        return ["no lessons in the next two weeks"]

    async def _unread_mail(self, page: Page, days: int) -> list[str]:
        tab = await self._outlook(page)
        rows = await self.conversations(tab, "inbox", 0, MAX_OVERVIEW_MAIL, None)
        unread = [r for r in rows if r.get("UnreadCount")]
        lines, _ = await self.conversation_lines(tab, unread, days)
        return lines


__all__ = ["EducamosDriver"]
