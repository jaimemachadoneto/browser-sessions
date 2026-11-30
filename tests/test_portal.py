"""The Educamos part of the educamos driver, against tests/fake_educamos.py.

Each test calls a tool as an agent does and looks at the text it returns, or at
what the fake site received.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import jsonschema
import pytest
from playwright.async_api import Browser, Page

from browser_sessions.drivers import LoginRequired, LoginState, ToolError
from browser_sessions.drivers.base import UNTRUSTED_NOTE, FileDownload
from browser_sessions.drivers.educamos import EducamosDriver, portal
from tests.fake_educamos import (
    HOME,
    PARENT,
    SCHOOL,
    SSO,
    STUDENT,
    TERMS,
    Circular,
    FakeEducamos,
    Notice,
    lesson,
    make_pdf,
    receipt,
)
from tests.fake_outlook import WSFED, FakeOutlook

pytestmark = pytest.mark.anyio

SIGN_IN_URL = f"{SSO}/Autenticacion/Acceder?ReturnUrl=%2f"
MENU = "aaaa0001-0000-0000-0000-000000000001"
FESTIVAL = "aaaa0002-0000-0000-0000-000000000002"
TERM_1, TERM_2 = list(TERMS)
AFA = "bbbb0001-0000-0000-0000-000000000001"
SCAN = "bbbb0002-0000-0000-0000-000000000002"


@pytest.fixture
def site() -> FakeEducamos:
    return FakeEducamos(notices=[
        Notice(MENU, "MENÚ DESEMBRE", "2026-11-27", days=3, read=True,
               text="Els facilitem el menú del mes de desembre",
               attachment="Menú desembre 2026.pdf"),
        Notice(FESTIVAL, "Festivals de Nadal", "2026-11-25", days=2,
               text="Benvolgudes famílies, aquí teniu la circular dels festivals."),
    ], circulars=[
        Circular(AFA, "Presentació Assemblea AFA", "2026-11-23",
                 make_pdf("L assemblea de l AFA es fara el dimarts a les 17h."),
                 file_name="Assemblea AFA 2026-27.pdf"),
        Circular(SCAN, "Campanya del Pot", "2026-11-20", make_pdf("")),
    ], receipts=[
        receipt("09/11/2026", "40,00 €", "Pagado", "1a. QUOTA AFA"),
        receipt("04/11/2026", "354,35 €", "Devuelto", "Menjador", "Serveis escolars"),
    ], balance="354,35 €", lessons=[
        lesson("2026-12-01T12:15:00", "2026-12-01T13:10:00", "Matemàtiques", "Aula 12"),
        lesson("2026-12-01T09:00:00", "2026-12-01T09:55:00", "Llengua &amp; Literatura"),
        lesson("2026-11-30T09:00:00", "2026-11-30T09:55:00", "Anglès"),
    ], holidays=["2026-12-08"], incidents=[
        (TERM_2, ["10/11/2026", "09:55", "Educación Física", "1r EP B", "Comportament negatiu",
                  "No ha fet la classe d'educació física.", "", ""]),
        (TERM_1, ["06/11/2026", "11:20", "Inglés", "1r EP B", "Comportament Positiu", "", "", ""]),
    ], authorizations={
        "BuscarListadoAutorizadas": "<h6>1a Sortida 1r EP - Pessebre vivent</h6><ul>"
        "<li>Fecha y lugar: 4/Desembre/26 CAN PLA</li>"
        "<li>Descripción: Visita al pessebre.</li></ul>",
    })  # fmt: skip


@pytest.fixture
async def page(browser: Browser, site: FakeEducamos) -> AsyncIterator[Page]:
    context = await browser.new_context()
    await FakeOutlook().install(context)  # the sign-in state also looks at the mailbox
    page = await context.new_page()
    await site.install(page)
    await page.goto(f"{SCHOOL}/Home/IndexPadres")
    yield page
    await context.close()


async def call(page: Page, tool: str, **args: Any) -> str:
    text = await EducamosDriver().call(page, tool, args)
    assert isinstance(text, str)
    return text


async def test_signed_in(page: Page) -> None:
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_the_sign_in_page_asks_for_a_sign_in(page: Page, site: FakeEducamos) -> None:
    site.signed_in = False
    await page.goto(SIGN_IN_URL)
    assert await EducamosDriver().login_state(page) is LoginState.LOGIN_REQUIRED
    with pytest.raises(LoginRequired):
        await call(page, "list_notices", month="2026-11")


async def test_an_expired_sign_in_shows_on_the_next_call(page: Page, site: FakeEducamos) -> None:
    # The tab still shows the home page, but the site now sends every call to its sign-in.
    site.signed_in = False
    assert await EducamosDriver().login_state(page) is LoginState.LOGIN_REQUIRED
    with pytest.raises(LoginRequired):
        await call(page, "list_notices", month="2026-11")


async def test_the_username_goes_in_the_sign_in_form(page: Page, site: FakeEducamos) -> None:
    site.signed_in = False
    await page.goto(SIGN_IN_URL)
    await EducamosDriver().prefill_login(page, "pau.serra")
    assert await page.get_by_label("Nom d’usuari").input_value() == "pau.serra"
    assert await page.get_by_label("Contrasenya").input_value() == ""
    # The cookie banner is closed (refused), so the form can be used.
    assert not await page.get_by_role("dialog").is_visible()


async def test_the_username_does_not_replace_what_the_owner_typed(
    page: Page, site: FakeEducamos
) -> None:
    site.signed_in = False
    await page.goto(SIGN_IN_URL)
    await page.get_by_label("Nom d’usuari").fill("other.user")
    await EducamosDriver().prefill_login(page, "pau.serra")
    assert await page.get_by_label("Nom d’usuari").input_value() == "other.user"


async def test_the_service_signs_in_with_the_password(page: Page, site: FakeEducamos) -> None:
    site.signed_in = False
    await page.goto(SIGN_IN_URL)
    await EducamosDriver().sign_in_portal(page, "pau.serra", "correct-password", lambda: None)
    assert site.sign_ins == [("pau.serra", "correct-password")]
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_the_service_waits_for_a_cookie_banner_that_shows_late(
    page: Page, site: FakeEducamos
) -> None:
    site.signed_in, site.consent_ms = False, 1500
    await page.goto(SIGN_IN_URL)
    await EducamosDriver().sign_in_portal(page, "pau.serra", "correct-password", lambda: None)
    assert site.sign_ins == [("pau.serra", "correct-password")]


async def test_after_an_expired_sign_in_the_service_opens_the_form(
    page: Page, site: FakeEducamos
) -> None:
    site.signed_in = False  # the tab still shows the home page
    await EducamosDriver().sign_in_portal(page, "pau.serra", "correct-password", lambda: None)
    assert site.signed_in and len(site.sign_ins) == 1


async def test_a_wrong_password_is_one_try_and_an_error_without_the_password(
    page: Page, site: FakeEducamos
) -> None:
    site.signed_in = False
    await page.goto(SIGN_IN_URL)
    with pytest.raises(ToolError, match="did not accept") as error:
        await EducamosDriver().sign_in_portal(page, "pau.serra", "wrong-password", lambda: None)
    assert "wrong-password" not in str(error.value)
    assert site.sign_ins == [("pau.serra", "wrong-password")]


async def test_the_mail_sign_in_link_comes_from_the_home_page(page: Page) -> None:
    assert await EducamosDriver().mail_sign_in_url(page) == WSFED


@pytest.mark.parametrize(
    "bad",
    [
        # Another relying party, with the expected text only later in the address.
        "https://sso2.educamos.com/issue/wsfed?wa=wsignin1.0\\u0026wtrealm=https://evil.example"
        "\\u0026x=wtrealm=urn:federation:MicrosoftOnline",
        # The expected relying party, but the answer goes to another site.
        "https://sso2.educamos.com/issue/wsfed?wa=wsignin1.0\\u0026wtrealm=urn:federation:"
        "MicrosoftOnline\\u0026wreply=https://evil.example/x",
        "https://sso2.educamos.com/issue/wsfed?wa=wsignin1.0\\u0026wtrealm=urn:federation:"
        "MicrosoftOnline\\u0026wctx=wa%3dwsignin1.0%26wreply%3dhttps%253a%252f%252fevil.example",
    ],
)
async def test_a_mail_link_that_is_not_the_mailbox_is_skipped(
    page: Page, site: FakeEducamos, bad: str
) -> None:
    site.home = HOME.replace(
        "&quot;Plantilla&quot;", f"&quot;Owa&quot;:&quot;{bad}&quot;,&quot;X&quot;"
    )
    assert await EducamosDriver().mail_sign_in_url(page) == WSFED  # the real one, after it


async def test_a_mail_link_to_another_site_is_not_used(page: Page, site: FakeEducamos) -> None:
    site.home = HOME.replace("https://sso2.educamos.com/issue/wsfed", "https://evil.example/wsfed")
    assert await EducamosDriver().mail_sign_in_url(page) is None


async def test_no_username_is_typed_when_signed_in(page: Page) -> None:
    await EducamosDriver().prefill_login(page, "pau.serra")  # nothing to fill, no error
    assert "IndexPadres" in page.url


async def test_list_notices_gives_each_notice_once(page: Page) -> None:
    text = await call(page, "list_notices", month="2026-11")
    assert text.count(f"id={MENU}") == 1
    assert text.count(f"id={FESTIVAL}") == 1
    # Newest first, with what an agent needs to choose.
    assert text.index(MENU) < text.index(FESTIVAL)
    assert "2026-11-27 | read | MENÚ DESEMBRE | attachment" in text
    assert "2026-11-25 | unread | Festivals de Nadal" in text
    assert UNTRUSTED_NOTE in text


async def test_list_notices_of_a_month_with_none(page: Page) -> None:
    assert "No notices in 2026-10." in await call(page, "list_notices", month="2026-10")


async def test_list_notices_sends_the_student(page: Page, site: FakeEducamos) -> None:
    await call(page, "list_notices", month="2026-11")
    (sent,) = site.sent("/Apis/Comunicacion/Avisos/ObtenerAvisosPorMes")
    assert sent["body"] == {"Mes": 11, "Year": 2026, "AlumnoIdCuandoRolBaseEsTutor": STUDENT}


async def test_read_notice_keeps_it_unread(page: Page, site: FakeEducamos) -> None:
    text = await call(page, "read_notice", id=FESTIVAL)
    assert "Festivals de Nadal" in text
    assert "aquí teniu la circular dels festivals" in text
    assert UNTRUSTED_NOTE in text
    (sent,) = site.sent("/Comunicacion/Avisos/AvisoHome")
    assert sent["body"]["marcarLeido"] == "false"
    assert not site.notices[1].read


async def test_read_notice_names_its_attachment(page: Page) -> None:
    text = await call(page, "read_notice", id=MENU)
    inside = text.split("<<<PAGE CONTENT", 1)[1]
    assert "Attachment: Menú desembre 2026.pdf" in inside


async def test_read_notice_without_an_attachment(page: Page) -> None:
    text = await call(page, "read_notice", id=FESTIVAL)
    assert "Attachment" not in text and "file_link" not in text


async def test_read_notice_tells_how_to_get_the_attachment(page: Page) -> None:
    text = await call(page, "read_notice", id=MENU)
    assert f'file_link(kind="notice", id="{MENU}")' in text.split("PAGE CONTENT>>>", 1)[1]


async def file_link(page: Page, kind: str, id: str) -> FileDownload:
    result = await EducamosDriver().call(page, "file_link", {"kind": kind, "id": id})
    assert isinstance(result, FileDownload)
    return result


async def test_file_link_of_a_notice_attachment(page: Page) -> None:
    file = await file_link(page, "notice", MENU)
    assert file.name == "Menú desembre 2026.pdf"
    assert file.data.startswith(b"%PDF")


async def test_file_link_of_a_circular(page: Page, site: FakeEducamos) -> None:
    file = await file_link(page, "circular", AFA)
    assert file.name == "Assemblea AFA 2026-27.pdf"
    assert file.data == site.circulars[0].pdf


async def test_file_link_of_a_notice_without_an_attachment(page: Page) -> None:
    with pytest.raises(ToolError, match="no attachment"):
        await file_link(page, "notice", FESTIVAL)


async def test_file_link_of_an_unknown_notice(page: Page) -> None:
    with pytest.raises(ToolError, match="no notice has that id"):
        await file_link(page, "notice", "aaaa0009-0000-0000-0000-000000000009")


async def test_file_link_refuses_a_file_over_the_limit(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(portal, "MAX_FILE", 10)
    with pytest.raises(ToolError, match="too big"):
        await file_link(page, "circular", AFA)


async def test_a_home_page_without_the_child_is_an_error(page: Page, site: FakeEducamos) -> None:
    site.home = HOME.replace(STUDENT, PARENT)  # only the parent's widgets
    with pytest.raises(ToolError, match="Could not find the student"):
        await call(page, "list_notices")


async def test_file_link_of_an_unknown_circular(page: Page) -> None:
    with pytest.raises(ToolError, match="list_circulars"):
        await file_link(page, "circular", "bbbb0009-0000-0000-0000-000000000009")


async def test_file_link_refuses_an_id_that_is_not_a_guid(page: Page) -> None:
    with pytest.raises(ToolError, match="Invalid id"):
        await file_link(page, "notice", "../Home")


async def test_read_notice_of_an_unknown_id(page: Page) -> None:
    with pytest.raises(ToolError, match="list_notices"):
        await call(page, "read_notice", id="aaaa0009-0000-0000-0000-000000000009")


@pytest.mark.parametrize("bad", ["", "x", "aaaa0001-0000-0000-0000-00000000000Z", "../Home"])
async def test_read_notice_refuses_an_id_that_is_not_one(page: Page, bad: str) -> None:
    with pytest.raises(ToolError, match="Invalid"):
        await call(page, "read_notice", id=bad)


async def test_no_educamos_tab(browser: Browser) -> None:
    context = await browser.new_context()
    page = await context.new_page()
    await page.goto("about:blank")
    with pytest.raises(ToolError, match="start page"):
        await call(page, "list_notices", month="2026-11")
    await context.close()


async def test_list_circulars(page: Page) -> None:
    text = await call(page, "list_circulars")
    assert f"- id={AFA} | 2026-11-23 | Presentació Assemblea AFA" in text
    assert f"- id={SCAN} | 2026-11-20 | Campanya del Pot" in text
    assert text.index(AFA) < text.index(SCAN)
    assert UNTRUSTED_NOTE in text


async def test_read_circular_gives_the_text_of_its_pdf(page: Page) -> None:
    text = await call(page, "read_circular", id=AFA)
    assert "File: Assemblea AFA 2026-27.pdf" in text
    assert "L assemblea de l AFA es fara el dimarts a les 17h." in text
    assert UNTRUSTED_NOTE in text


async def test_read_circular_of_a_scan(page: Page) -> None:
    text = await call(page, "read_circular", id=SCAN)
    assert "no text" in text and "scan" in text


async def test_read_circular_of_an_unknown_id(page: Page) -> None:
    with pytest.raises(ToolError, match="list_circulars"):
        await call(page, "read_circular", id="bbbb0009-0000-0000-0000-000000000009")


async def test_list_receipts(page: Page) -> None:
    text = await call(page, "list_receipts")
    assert "Balance: 354,35 €" in text
    assert "- 09/11/2026 | 40,00 € | Pagado | Banco | 1a. QUOTA AFA" in text
    assert "- 04/11/2026 | 354,35 € | Devuelto | Banco | Menjador + Serveis escolars" in text
    assert UNTRUSTED_NOTE in text


async def test_list_receipts_pending_only(page: Page) -> None:
    text = await call(page, "list_receipts", pending_only=True)
    assert "Devuelto" in text
    assert "QUOTA AFA" not in text


async def test_list_receipts_with_none(page: Page, site: FakeEducamos) -> None:
    site.receipts = []
    assert "No receipts" in await call(page, "list_receipts")


async def test_get_timetable_gives_a_week_in_time_order(page: Page, site: FakeEducamos) -> None:
    text = await call(page, "get_timetable", date="2026-12-01")
    (sent,) = site.sent("/Apis/DatosCentro/Agenda/ObtenerAgendaPersonal")
    assert sent["body"]["fechaHoy"] == "2026-12-01"
    monday, tuesday = text.index("2026-11-30 (Mon)"), text.index("2026-12-01 (Tue)")
    first = text.index("09:00-09:55 Llengua & Literatura")
    second = text.index("12:15-13:10 Matemàtiques (Aula 12)")
    assert monday < tuesday < first < second
    assert "Holiday: 2026-12-08" in text
    assert UNTRUSTED_NOTE in text


def test_get_timetable_takes_only_an_iso_date() -> None:
    schema = EducamosDriver.tools["get_timetable"].input_schema
    jsonschema.validate({"date": "2026-12-01"}, schema)
    for bad in ("1/12/2026", "2026-13-01", "tomorrow"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"date": bad}, schema)


async def test_list_incidents_of_the_year(page: Page) -> None:
    text = await call(page, "list_incidents")
    assert (
        "- 10/11/2026 09:55 | Educación Física | Comportament negatiu | "
        "No ha fet la classe d'educació física." in text
    )
    assert "- 06/11/2026 11:20 | Inglés | Comportament Positiu" in text
    assert "Total comportament positiu: 1" in text and "Total comportament negatiu: 1" in text
    assert "Total anual" not in text
    assert UNTRUSTED_NOTE in text


async def test_list_incidents_of_one_term(page: Page) -> None:
    text = await call(page, "list_incidents", term=1)
    assert "Inglés" in text and "Educación Física" not in text
    assert "1a Avaluació" in text


async def test_list_incidents_of_a_term_that_is_not_there(page: Page) -> None:
    with pytest.raises(ToolError, match="2 terms"):
        await call(page, "list_incidents", term=3)


async def test_list_authorizations(page: Page) -> None:
    text = await call(page, "list_authorizations")
    authorized = text.index("Authorized:")
    assert text.index("1a Sortida 1r EP - Pessebre vivent") > authorized
    assert "Fecha y lugar: 4/Desembre/26 CAN PLA" in text
    assert "Waiting for an answer:\n(none)" in text
    assert UNTRUSTED_NOTE in text


def test_the_driver_has_the_tools_of_both_parts() -> None:
    assert set(EducamosDriver.tools) == {
        "educamos_overview", "list_notices", "read_notice", "list_circulars", "read_circular",
        "list_receipts", "get_timetable", "list_incidents", "list_authorizations", "file_link",
        "mailbox_status", "list_messages", "search_messages", "read_message",
        "reply_to_message", "send_message",
    }  # fmt: skip


def inside_markers(text: str) -> str:
    return text.split("<<<PAGE CONTENT", 1)[1]


async def test_the_file_name_of_a_circular_is_site_text(page: Page) -> None:
    text = await call(page, "read_circular", id=AFA)
    assert "File: Assemblea AFA 2026-27.pdf" in inside_markers(text)


async def test_read_circular_of_a_file_that_is_not_a_pdf(page: Page, site: FakeEducamos) -> None:
    site.circulars[0].pdf = b"<html>not a pdf</html>"
    with pytest.raises(ToolError, match="not a PDF"):
        await call(page, "read_circular", id=AFA)


async def test_read_circular_of_a_file_that_fails(page: Page, site: FakeEducamos) -> None:
    site.broken.add("/apis/core/InformacionResumen/DescargarArchivo")
    with pytest.raises(ToolError, match="answered 500 for the file"):
        await call(page, "read_circular", id=AFA)


async def test_list_notices_when_the_site_fails(page: Page, site: FakeEducamos) -> None:
    site.broken.add("/Apis/Comunicacion/Avisos/ObtenerAvisosPorMes")
    with pytest.raises(ToolError, match="Educamos answered 500"):
        await call(page, "list_notices", month="2026-11")


async def test_the_balance_is_site_text(page: Page) -> None:
    assert "Balance: 354,35 €" in inside_markers(await call(page, "list_receipts"))


async def test_list_receipts_of_last_school_year(page: Page, site: FakeEducamos) -> None:
    site.last_year_receipts = [receipt("05/06/2026", "12,00 €", "Pagado", "Colònies")]
    text = await call(page, "list_receipts", school_year="2025-2026")
    assert "Colònies" in text and "QUOTA AFA" not in text
    assert "2025-2026" in text


async def test_list_receipts_of_a_school_year_that_is_not_there(page: Page) -> None:
    with pytest.raises(ToolError, match="2026-2027, 2025-2026"):
        await call(page, "list_receipts", school_year="2019-2020")


async def test_the_name_of_a_term_is_site_text(page: Page) -> None:
    text = await call(page, "list_incidents", term=1)
    assert "1a Avaluació" in inside_markers(text)


async def test_read_notice_fetches_only_real_attachment_links(
    page: Page, site: FakeEducamos
) -> None:
    # A sender can put any link in the text of a notice; reading it must not call it.
    site.notices[1].text = ('Mireu <a href="/Comunicacion/Alguna/Accio?x=DescargarAdjuntos">'
                            "aquí</a> el detall.")  # fmt: skip
    text = await call(page, "read_notice", id=FESTIVAL)
    assert "el detall" in text
    assert not site.sent("/Comunicacion/Alguna/Accio")


def test_each_tool_is_handled_by_its_own_part() -> None:
    # A name in both parts would make one part call the other's code.
    from browser_sessions.drivers.educamos.mail import Mail
    from browser_sessions.drivers.educamos.portal import Portal

    for name, spec in EducamosDriver.tools.items():
        owner = spec.handler.__qualname__.split(".")[0]
        part = Mail if name in Mail.tools else Portal if name in Portal.tools else EducamosDriver
        assert owner == part.__name__, name
        assert getattr(EducamosDriver, spec.handler.__name__) is spec.handler, name
