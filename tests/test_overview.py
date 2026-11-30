"""educamos_overview: one digest of the portal and the mailbox, against both fake sites."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from playwright.async_api import Browser, Page

from browser_sessions.drivers.base import UNTRUSTED_NOTE, LoginState, ToolError
from browser_sessions.drivers.educamos import EducamosDriver
from tests.fake_educamos import (
    HOME,
    SCHOOL,
    TERMS,
    Circular,
    FakeEducamos,
    Notice,
    lesson,
    make_pdf,
    receipt,
)
from tests.fake_outlook import Conversation, FakeOutlook, Message

pytestmark = pytest.mark.anyio

NEW_NOTICE = "aaaa0001-0000-0000-0000-000000000001"
OLD_NOTICE = "aaaa0002-0000-0000-0000-000000000002"
NEW_CIRCULAR = "bbbb0001-0000-0000-0000-000000000001"
OLD_CIRCULAR = "bbbb0002-0000-0000-0000-000000000002"
TERM_1 = next(iter(TERMS))


@pytest.fixture
def site() -> FakeEducamos:
    return FakeEducamos(
        notices=[
            Notice(NEW_NOTICE, "MENÚ DESEMBRE", "2026-11-27", days=3),
            Notice(OLD_NOTICE, "Castanyada", "2026-11-02", read=True),
        ],
        circulars=[
            Circular(NEW_CIRCULAR, "Assemblea AFA", "2026-11-23", make_pdf("x")),
            Circular(OLD_CIRCULAR, "Inici de curs", "2026-09-01", make_pdf("x")),
        ],
        receipts=[
            receipt("09/11/2026", "40,00 €", "Pagado", "Quota AFA"),
            receipt("04/11/2026", "354,35 €", "Devuelto", "Menjador"),
        ],
        balance="354,35 €",
        lessons=[
            lesson("2026-11-30T09:00:00", "2026-11-30T09:55:00", "Anglès"),
            lesson("2026-12-01T09:00:00", "2026-12-01T09:55:00", "Matemàtiques"),
        ],
        incidents=[
            (
                TERM_1,
                ["24/11/2026", "11:20", "Música", "1r EP B", "Comportament Positiu", "", "", ""],
            ),
            (
                TERM_1,
                [
                    "10/11/2026",
                    "09:55",
                    "Educació Física",
                    "1r EP B",
                    "Comportament negatiu",
                    "No ha fet la classe.",
                    "",
                    "",
                ],
            ),
        ],  # fmt: skip
        authorizations={
            "BuscarListadoNoAutorizadas": "<h6>Sortida al teatre</h6>"
            "<ul><li>Fecha: 12/12/26</li></ul>"
        },
    )


@pytest.fixture
def outlook() -> FakeOutlook:
    def conv(n: str, when: str, unread: int) -> Conversation:
        return Conversation(n, f"Topic {n}", [Message(f"i-{n}", "Anna Puig",
                                                      "m@school.example", when, "<p>Hola</p>")],
                            unread=unread)  # fmt: skip

    return FakeOutlook(conversations=[
        conv("conv-new-unread", "2026-11-27T14:02:00+01:00", 1),
        conv("conv-new-read", "2026-11-28T10:00:00+01:00", 0),
        conv("conv-old-unread", "2026-11-03T10:00:00+01:00", 1),
    ])  # fmt: skip


@pytest.fixture
async def page(browser: Browser, site: FakeEducamos, outlook: FakeOutlook) -> AsyncIterator[Page]:
    context = await browser.new_context(timezone_id="Europe/Madrid")
    await outlook.install(context)  # the mailbox tab opens when the overview needs it
    await context.clock.set_fixed_time("2026-11-29T12:00:00+01:00")  # a Sunday
    page = await context.new_page()
    await site.install(page)
    await page.goto(f"{SCHOOL}/Home/IndexPadres")
    yield page
    await context.close()


async def overview(page: Page, args: dict[str, Any]) -> str:
    text = await EducamosDriver().call(page, "educamos_overview", args)
    assert isinstance(text, str)
    return text


async def test_overview_of_the_last_7_days(page: Page) -> None:
    text = await overview(page, {})
    assert UNTRUSTED_NOTE in text
    inside = text.split("<<<PAGE CONTENT\n", 1)[1]
    sections = {s.split(":\n", 1)[0]: s for s in inside.split("\n\n")}
    assert f"id={NEW_NOTICE}" in sections["Notices"] and OLD_NOTICE not in text
    assert f"id={NEW_CIRCULAR}" in sections["Circulars"] and OLD_CIRCULAR not in text
    assert "Sortida al teatre" in sections["Authorizations waiting for an answer"]
    assert "24/11/2026 11:20 | Música" in sections["Incidents"]
    assert "Educació Física" not in text
    assert "354,35 € | Devuelto" in sections["Receipts to pay"]
    assert "Balance: 354,35 €" in sections["Receipts to pay"]
    assert "Quota AFA" not in text
    # Sunday: the next school day is Monday.
    assert "2026-11-30 (Mon)" in sections["Next school day"]
    assert "09:00-09:55 Anglès" in sections["Next school day"]
    assert "Matemàtiques" not in text
    assert "id=conv-new-unread" in sections["Unread mail"]
    assert "conv-new-read" not in text and "conv-old-unread" not in text


async def test_overview_of_more_days(page: Page) -> None:
    text = await overview(page, {"days": 30})
    assert OLD_NOTICE in text and "Educació Física" in text and "conv-old-unread" in text


async def test_a_section_that_fails_does_not_hide_the_others(
    page: Page, site: FakeEducamos
) -> None:
    site.broken.add("/GestionEconomica/MisRecibos/ObtenerDatosMisRecibos")
    text = await overview(page, {})
    assert "Receipts to pay:\nunavailable: Educamos answered 500" in text
    assert f"id={NEW_NOTICE}" in text
    assert "id=conv-new-unread" in text


async def test_without_a_mailbox_sign_in(page: Page, outlook: FakeOutlook) -> None:
    outlook.signed_in = False
    text = await overview(page, {})
    assert "Unread mail:\nunavailable: a sign-in is needed" in text
    assert f"id={NEW_NOTICE}" in text


async def test_a_section_with_an_unexpected_error(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(self: EducamosDriver, tab: Page) -> list[dict[str, str]]:
        raise RuntimeError("a shape nobody expected")

    monkeypatch.setattr(EducamosDriver, "circulars", broken)
    text = await overview(page, {})
    assert "Circulars:\nunavailable: it failed unexpectedly" in text
    assert f"id={NEW_NOTICE}" in text and "id=conv-new-unread" in text


async def test_the_next_school_day_skips_a_holiday(page: Page, site: FakeEducamos) -> None:
    site.holidays = ["2026-11-30"]
    text = await overview(page, {})
    assert "2026-12-01 (Tue)" in text and "Matemàtiques" in text
    assert "Anglès" not in text


async def test_no_lessons_in_the_next_two_weeks(page: Page, site: FakeEducamos) -> None:
    site.lessons = []
    text = await overview(page, {})
    assert "Next school day:\nno lessons in the next two weeks" in text


async def test_nothing_new(page: Page, site: FakeEducamos, outlook: FakeOutlook) -> None:
    site.notices, site.circulars, site.incidents, site.authorizations = [], [], [], {}
    site.receipts, site.balance = [], ""
    outlook.conversations = []
    text = await overview(page, {})
    for section in ("Notices", "Circulars", "Authorizations waiting for an answer",
                    "Incidents", "Receipts to pay", "Unread mail"):  # fmt: skip
        assert f"{section}:\n(nothing new)" in text


async def test_new_incidents_come_with_the_totals_of_the_year(
    page: Page, site: FakeEducamos
) -> None:
    site.incidents.append(
        (TERM_1, ["fecha", "10:00", "Música", "1r EP B", "Comportament Positiu", "", "", ""])
    )
    text = await overview(page, {})
    assert "Year so far: Total comportament positiu: 1; Total comportament negatiu: 1" in text
    assert "| fecha" not in text and "- fecha" not in text  # a row without a date is left out


async def test_a_signed_out_mailbox_means_a_sign_in_is_needed(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.signed_in = False
    assert await EducamosDriver().login_state(page) is LoginState.LOGIN_REQUIRED


async def test_the_sign_in_signs_in_only_the_part_that_needs_it(
    page: Page, site: FakeEducamos, outlook: FakeOutlook
) -> None:
    outlook.signed_in = False
    await EducamosDriver().sign_in(page, "pau.serra", "correct-password", lambda: None)
    assert site.sign_ins == [] and outlook.prompts == ["trust", "kmsi"]
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_the_sign_in_signs_in_both_parts(
    page: Page, site: FakeEducamos, outlook: FakeOutlook
) -> None:
    site.signed_in = outlook.signed_in = False
    await EducamosDriver().sign_in(page, "pau.serra", "correct-password", lambda: None)
    assert site.sign_ins == [("pau.serra", "correct-password")]
    assert outlook.prompts == ["trust", "kmsi"]
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_a_mailbox_that_does_not_answer_does_not_hide_a_signed_in_portal(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.status["FindConversation"] = 500
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_the_sign_in_needs_a_mail_link(
    page: Page, site: FakeEducamos, outlook: FakeOutlook
) -> None:
    outlook.signed_in = False
    site.home = HOME.replace("&quot;Owa&quot;", "&quot;Other&quot;")
    with pytest.raises(ToolError, match="no mail link"):
        await EducamosDriver().sign_in(page, "pau.serra", "correct-password", lambda: None)
