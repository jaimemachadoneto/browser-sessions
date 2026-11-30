"""The portal part of Educamos: what the school shows a parent.

The tools make the calls the Educamos pages make themselves (JSON, and small
HTML fragments), from inside the signed-in Educamos tab, so the session cookies
go with them. Nothing here opens a link or acts: every tool only reads.
"""

from __future__ import annotations

import asyncio
import base64
import html
import io
import json
import re
from collections.abc import Callable
from datetime import date, datetime
from email.header import decode_header, make_header
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from pypdf import PdfReader

from ..base import Driver, FileDownload, LoginRequired, LoginState, ToolError, tool, untrusted
from .common import TEXT_JS, host, host_in, one_line

GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
GUID_RE = re.compile(rf"^{GUID}$", re.I)
ZERO_GUID = "00000000-0000-0000-0000-000000000000"
MONTH_RE = r"^\d{4}-(0[1-9]|1[0-2])$"
DATE_RE = r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$"

# Each widget on the home page of a parent has a PersonaId: the id of the child or of the
# parent. The parent id is also in propietarioImagen. The HTML keeps the quotes as &quot;.
PERSON_RE = re.compile(rf"PersonaId&quot;:&quot;({GUID})", re.I)
PARENT_RE = re.compile(rf"propietarioImagen=({GUID})", re.I)
SCHOOL_YEAR_RE = re.compile(rf'id="hdnCalendarioUsuarioActual"\s+value="({GUID})"', re.I)

MAX_TEXT = 30_000
# The four lists of the authorizations page, by the name of their search call.
# shortcut: the label of each list comes from the names of the calls and the headings of
# the page. Only the list "authorized" had items on the real site, so only that label is
# confirmed. Check the other labels when those lists have items.
AUTHORIZATION_LISTS = (
    ("BuscarListadoNoAutorizadas", "Waiting for an answer"),
    ("BuscarListadoAutorizadas", "Authorized"),
    ("BuscarListadoActNoAutorizadas", "Not authorized"),
    ("BuscarListadoActividadesSinRespuesta", "Closed without an answer"),
)
# How Educamos says that a list is empty ("No hay actividades ...", "No hay resultados ...").
NONE_RE = re.compile(r"^No hay\b", re.I)

# This is the role of a parent. Roles 3 and 4 gave the same circulars on the real site.
PARENT_ROLE = 3

# The sign-in page of Educamos, in Catalan, Spanish and English.
LABELS = {
    "username": re.compile(r"^(Nom d.usuari|Nombre de usuario|Usuario|User ?name)$", re.I),
    "password": re.compile(r"^(Contrasenya|Contraseña|Clave|Password)$", re.I),
    "sign_in": re.compile(r"^(Accedeix|Acceder|Entrar|Sign in)$", re.I),
    "refuse_cookies": re.compile(
        r"^(Rechazar y cerrar|Rebutja i tanca|Refusar i tancar|Reject and close)", re.I
    ),
}

# One call as the page makes it. "redirect: manual" keeps a call that the site
# sends to its sign-in page from following it: that means the sign-in expired.
FETCH_JS = """async ([url, method, kind, body]) => {
  const init = {method, redirect: "manual", headers: {"x-requested-with": "XMLHttpRequest"}};
  if (kind === "json") {
    init.headers["content-type"] = "application/json";
    init.body = JSON.stringify(body);
  } else if (kind === "form") {
    init.headers["content-type"] = "application/x-www-form-urlencoded; charset=UTF-8";
    init.body = new URLSearchParams(body);
  }
  const r = await fetch(url, init);
  if (r.type === "opaqueredirect") return {status: 0, redirected: true, text: ""};
  return {status: r.status, redirected: false, text: await r.text()};
}"""

# A file (a circular's PDF), as base64: evaluate can only return text.
FILE_JS = """async ([url, max]) => {
  const r = await fetch(url, {redirect: "manual"});
  if (r.type === "opaqueredirect") return {status: 0, redirected: true};
  const out = {status: r.status, redirected: false,
               disposition: r.headers.get("content-disposition") || ""};
  if (r.status !== 200) return out;
  // Stop at the limit: a big file must not fill the memory of the browser.
  out.size = Number(r.headers.get("content-length") || 0);
  if (out.size > max) { r.body?.cancel(); return out; }
  const reader = r.body.getReader(), parts = [];
  out.size = 0;
  for (let c = await reader.read(); !c.done; c = await reader.read()) {
    out.size += c.value.length;
    if (out.size > max) { reader.cancel(); return out; }
    parts.push(c.value);
  }
  const bytes = new Uint8Array(out.size);
  let at = 0;
  for (const p of parts) { bytes.set(p, at); at += p.length; }
  let s = "";
  for (let i = 0; i < bytes.length; i += 32768) {
    s += String.fromCharCode(...bytes.subarray(i, i + 32768));
  }
  out.base64 = btoa(s);
  return out;
}"""
MAX_FILE = 20_000_000
# The sign-in link to the school's Microsoft 365 mailbox: only on Educamos's own sign-in host.
WSFED_URL = "https://sso2.educamos.com/issue/wsfed?"
# The home page has the Microsoft 365 links as a JSON object in an attribute: quotes as
# &quot;, and "&" as \u0026. The mailbox link has the key "Owa".
MAIL_LINK_RE = re.compile(r"&quot;Owa&quot;:&quot;(https://[^&\"\s]+)&quot;")
CONSENT_WAIT_MS = 5_000
FORM_WAIT_MS = 15_000
SIGN_IN_WAIT_MS = 30_000  # the site's answer to the form
MAX_PDF_PAGES = 50
PDF_SECONDS = 30
MAX_ATTACHMENTS = 5

# The file name of a download, from its headers only: the body is not read.
FILE_NAME_JS = """async (url) => {
  const r = await fetch(url, {redirect: "manual", signal: AbortSignal.timeout(10000)});
  const disposition = r.headers.get("content-disposition") || "";
  if (r.body) await r.body.cancel();
  return r.status === 200 ? disposition : "";
}"""

# The school years of the receipts page: [label, id], as its search form lists them.
YEARS_JS = """(html) => [...new DOMParser().parseFromString(html, "text/html")
  .querySelectorAll("select[name=CalendarioEscolarId] option")]
  .map(o => [o.textContent.trim(), o.value])"""
YEAR_RE = r"^\d{4}-\d{4}$"
ATTACHMENT_RE = re.compile(rf"^/Avisos/DescargarAdjuntos\?avisoId={GUID}$", re.I)

NOTICE_JS = f"""(html) => {{ {TEXT_JS}
  const d = new DOMParser().parseFromString(html, "text/html");
  return {{
    id: d.querySelector("#Id")?.value || "",
    title: d.querySelector("#Anuncio")?.value || "",
    text: text(d.querySelector("#AvisoDetalleHome")),
    attachments: [...d.querySelectorAll(".adjunto-aviso-detalle a[href]")]
      .map(a => a.getAttribute("href")),
  }};
}}"""

# A page's search forms with their own fields (the first value of each name), its
# terms (the options of #EvaluacionId) and its yearly totals.
PAGE_JS = """(html) => {
  const d = new DOMParser().parseFromString(html, "text/html");
  const forms = [...d.forms].map(f => {
    const fields = {};
    for (const [k, v] of new FormData(f)) if (!(k in fields)) fields[k] = String(v);
    return {action: f.getAttribute("action") || "", fields};
  });
  const terms = [...d.querySelectorAll("#EvaluacionId option")]
    .map(o => [o.value, o.textContent.trim()]);
  // The heading "Total anual" joins the first total in the text. A total never holds a
  // second "Total", so the match stops there.
  const totals = d.body.textContent.match(/Total (?:(?!Total)[^:\\n]){1,60}: *\\d+/g) || [];
  return {forms, terms, totals};
}"""

# The rows of the table in an HTML fragment, cell by cell; and the fragment's text.
FRAGMENT_JS = f"""(html) => {{ {TEXT_JS}
  const d = new DOMParser().parseFromString(html, "text/html");
  const rows = [...d.querySelectorAll("tbody tr")]
    .map(tr => [...tr.cells].map(c => text(c)))
    .filter(cells => cells.some(c => c));
  return {{rows, text: text(d.body)}};
}}"""

NOW_JS = "() => { const d = new Date(); return [d.getFullYear(), d.getMonth() + 1, d.getDate()]; }"


# The ids the home page of a parent gives.
IdKind = Literal["student", "parent", "school_year"]


class NotFound(ToolError):
    """The site has no such thing (404)."""


def _is_educamos(url: str) -> bool:
    return host_in(url, ("educamos.com",))


def _is_mailbox_sign_in(url: str) -> bool:
    """Whether url is Educamos's sign-in to the school's Microsoft 365 mailbox, and only
    that: the page holds text that others write, so a link must not send the account's
    sign-in to another site."""
    if not url.startswith(WSFED_URL):
        return False
    query = parse_qs(urlparse(url).query)
    ctx = parse_qs(query.get("wctx", [""])[0])
    return (
        query.get("wa") == ["wsignin1.0"]
        and query.get("wtrealm") == ["urn:federation:MicrosoftOnline"]
        and "wreply" not in query
        and len(ctx.get("wreply", [])) == 1
        and urlparse(ctx["wreply"][0]).hostname == "outlook.office365.com"
    )


async def _refuse_cookies(tab: Page) -> None:
    """The consent banner covers the form on a fresh profile: refuse the optional cookies.
    The banner shows some time after the form, so wait for it a short time."""
    refuse = tab.get_by_role("button", name=LABELS["refuse_cookies"]).first
    try:
        await refuse.wait_for(state="visible", timeout=CONSENT_WAIT_MS)
    except PlaywrightError:
        return  # no banner: a profile that answered it before
    await refuse.click()


def _is_sign_in(url: str) -> bool:
    return _is_educamos(url) and host(url).startswith("sso")


def _check_id(value: str, list_tool: str) -> str:
    if not GUID_RE.match(value):
        raise ToolError(f"Invalid id. Use an id from {list_tool}.")
    return value.lower()


class Portal(Driver):
    """The portal part: the tools work in the Educamos tab."""

    def __init__(self) -> None:
        super().__init__()
        # The child's and the parent's ids, read from the home page once.
        self._ids: dict[str, str] = {}

    @staticmethod
    def portal_tab(page: Page) -> Page | None:
        """Return the newest Educamos tab, or None. A tab on the sign-in page counts, because
        it shows that a sign-in is needed."""
        tabs = [p for p in page.context.pages if not p.is_closed() and _is_educamos(p.url)]
        signed = [p for p in tabs if not _is_sign_in(p.url)]
        return (signed or tabs or [None])[-1]

    async def portal_state(self, page: Page) -> LoginState:
        tab = self.portal_tab(page)
        if tab is None:
            return LoginState.UNKNOWN
        if _is_sign_in(tab.url):
            return LoginState.LOGIN_REQUIRED
        try:
            await self._call(tab, "/Home/ObtenerEtapaCursoGTM")
        except LoginRequired:
            return LoginState.LOGIN_REQUIRED
        except ToolError:
            return LoginState.UNKNOWN
        return LoginState.LOGGED_IN

    async def prefill_login(self, page: Page, username: str) -> None:
        tab = self.portal_tab(page)
        if tab is None or not _is_sign_in(tab.url):
            return
        await _refuse_cookies(tab)
        field = tab.get_by_label(LABELS["username"]).first
        if await field.count() and not await field.input_value():
            await field.fill(username)

    async def mail_sign_in_url(self, page: Page) -> str | None:
        """The "Mi correo" link of the home page: Educamos vouches for the account to
        Microsoft, so the mailbox signs in with no password. None if the page has none."""
        home = await self._call(await self._portal(page), "/Home/IndexPadres")
        for m in MAIL_LINK_RE.finditer(home):
            url = m[1].replace("\\u0026", "&")
            if _is_mailbox_sign_in(url):
                return url
        return None

    async def sign_in_portal(
        self, page: Page, username: str, password: str, count_try: Callable[[], None]
    ) -> None:
        """Sign in to Educamos with one try. Call count_try just before the password goes.
        Raise ToolError if the site refuses it, with no text of the browser: the error of
        a browser call can hold the typed password."""
        tab = self.portal_tab(page)
        if tab is None:
            raise ToolError("No Educamos page is open in the session's browser.")
        if not _is_sign_in(tab.url):
            # The tab still shows a page, but the site signed out: its address goes to the form.
            origin = urlparse(tab.url)
            await tab.goto(f"{origin.scheme}://{origin.netloc}/", wait_until="domcontentloaded")
            try:
                await tab.wait_for_url(_is_sign_in, timeout=10_000)
            except PlaywrightError:
                return  # the site is still signed in: it did not go to the form
        self._ids.clear()  # another account can have other ids
        try:
            await _refuse_cookies(tab)
            await tab.get_by_label(LABELS["username"]).first.fill(username)
            await tab.get_by_label(LABELS["password"]).first.fill(password)
            submit = tab.get_by_role("button", name=LABELS["sign_in"]).first
            await submit.wait_for(state="visible", timeout=FORM_WAIT_MS)
        except PlaywrightError:
            raise ToolError(
                "The Educamos sign-in form changed. The service did not sign in."
            ) from None
        count_try()
        try:
            await submit.click(timeout=FORM_WAIT_MS)
            await tab.wait_for_url(lambda url: not _is_sign_in(url), timeout=SIGN_IN_WAIT_MS)
        except PlaywrightError:
            raise ToolError(
                "Educamos did not accept the sign-in. Examine the username and the password."
            ) from None

    async def _portal(self, page: Page) -> Page:
        tab = self.portal_tab(page)
        if tab is None:
            raise ToolError(
                "No Educamos page is open in the session's browser. Ask the owner to set the start "
                "page of the session to the Educamos address of the school, then to restart it."
            )
        if _is_sign_in(tab.url):
            raise LoginRequired
        return tab

    @staticmethod
    def _url(tab: Page, path: str) -> str:
        """Return the address of `path` on the site of the tab. The path can come from a
        page of the site, for example a form action: refuse one that goes to another site."""
        origin = urlparse(tab.url)
        url = urljoin(f"{origin.scheme}://{origin.netloc}/", path)
        target = urlparse(url)
        if not path.startswith("/") or (target.scheme, target.netloc) != (
            origin.scheme,
            origin.netloc,
        ):
            raise ToolError("Educamos gave an address that is not on its own site.")
        return url

    def _answered(self, result: dict[str, Any], what: str = "") -> None:
        """Raise for a call the site sent to its sign-in page, or that it refused."""
        if result["redirected"]:
            self._ids.clear()
            raise LoginRequired
        # For the file of an unknown circular, the site gives the status 400 and not 404.
        if result["status"] in (400, 404) and what:
            raise NotFound(f"Educamos has no such {what}.")
        if result["status"] != 200:
            raise ToolError(
                f"Educamos answered {result['status']}{f' for the {what}' if what else ''}. "
                "Try again later. If it goes on, the site may have changed."
            )

    async def _call(
        self, tab: Page, path: str, method: str = "GET", kind: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> str:  # fmt: skip
        result = await tab.evaluate(FETCH_JS, [self._url(tab, path), method, kind, body])
        self._answered(result)
        return result["text"]

    async def _file(self, tab: Page, path: str) -> tuple[bytes, str]:
        """A file the site serves, and its file name. Raises NotFound for a missing one."""
        result = await tab.evaluate(FILE_JS, [self._url(tab, path), MAX_FILE])
        self._answered(result, "file")
        if "base64" not in result:
            raise ToolError(f"The file is too big to read ({result['size'] // 1_000_000} MB).")
        return base64.b64decode(result["base64"]), _file_name(result["disposition"])

    async def _json(self, tab: Page, path: str, **kwargs: Any) -> Any:
        text = await self._call(tab, path, **kwargs)
        try:
            return json.loads(text)
        except ValueError as e:
            raise ToolError(
                "Educamos sent something that is not JSON. The site may have changed."
            ) from e

    async def _id(self, tab: Page, which: IdKind) -> str:
        """The child's ("student") or parent's ("parent") id, or the school year's."""
        if which not in self._ids:
            home = await self._call(tab, "/Home/IndexPadres")
            for key, pattern in (("parent", PARENT_RE), ("school_year", SCHOOL_YEAR_RE)):
                if m := pattern.search(home):
                    self._ids[key] = m[1].lower()
            # The parent's widgets also give a PersonaId, so the child is the other person.
            parent = self._ids.get("parent")
            if parent and (kids := {p.lower() for p in PERSON_RE.findall(home)} - {parent}):
                # shortcut: with more than one child, this takes the lowest id. Add a child
                # argument to the tools then.
                self._ids["student"] = min(kids)
            if which not in self._ids:
                raise ToolError(
                    f"Could not find the {which} on the Educamos home page. "
                    "The site may have changed."
                )
        return self._ids[which]

    async def _month(self, tab: Page, value: str | None) -> tuple[int, int]:
        if value:
            year, month = value.split("-")
            return int(year), int(month)
        year, month, _ = await tab.evaluate(NOW_JS)
        return year, month

    @tool(
        "list_notices",
        "List the notices (avisos) the school published in a month, newest first: date, read "
        "or unread, title, and whether it has an attachment. Each line has an id for "
        "read_notice. Covers the current month unless you pass month (YYYY-MM).",
        {
            "type": "object",
            "properties": {"month": {"type": "string", "pattern": MONTH_RE}},
            "additionalProperties": False,
        },
    )
    async def list_notices(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._portal(page)
        year, month = await self._month(tab, args.get("month"))
        label = f"{year:04d}-{month:02d}"
        notices = await self.notices(tab, year, month)
        if not notices:
            return f"No notices in {label}."
        lines = [notice_line(r) for r in notices]
        return (f"Notices of {label}, newest first ({len(lines)}). Read one with read_notice.\n"
                + untrusted("\n".join(lines)))  # fmt: skip

    async def notices(self, tab: Page, year: int, month: int) -> list[dict[str, Any]]:
        """The notices of a month, each once, newest first."""
        rows = await self._json(
            tab, "/Apis/Comunicacion/Avisos/ObtenerAvisosPorMes", method="POST", kind="json",
            body={"Mes": month, "Year": year,
                  "AlumnoIdCuandoRolBaseEsTutor": await self._id(tab, "student")},
        )  # fmt: skip
        # The month view lists a notice once for each day it is shown: keep its first day.
        notices: dict[str, dict[str, Any]] = {}
        for row in sorted(_with_ids(rows), key=lambda r: str(r.get("FechaInicioPublicacion"))):
            notices.setdefault(row["Id"], row)
        return sorted(
            notices.values(), key=lambda r: str(r.get("FechaInicioPublicacion")), reverse=True
        )

    @tool(
        "read_notice",
        "Read a notice by id: its title, its text and the names of its attachments. The "
        "notice stays unread in Educamos.",
        {
            "type": "object",
            "properties": {"id": {"type": "string", "maxLength": 36}},
            "required": ["id"],
            "additionalProperties": False,
        },
    )
    async def read_notice(self, page: Page, args: dict[str, Any]) -> str:
        notice_id = _check_id(args["id"], "list_notices")
        tab = await self._portal(page)
        fragment = await self._call(
            tab, f"/Comunicacion/Avisos/AvisoHome?nocache={int(datetime.now().timestamp() * 1000)}",
            method="POST", kind="form",
            body={"idSeleccion": notice_id, "marcarLeido": "false",
                  "personaHijoId": await self._id(tab, "student")},
        )  # fmt: skip
        notice = await tab.evaluate(NOTICE_JS, fragment)
        if notice["id"].lower() != notice_id:
            raise ToolError("No notice with that id. Use an id from list_notices.")
        text = notice["text"][:MAX_TEXT]
        body = f"Title: {one_line(notice['title'])}\n\n{text}"
        # Only the site's own attachment links: the sender of a notice writes its text, and
        # the driver must not call a link of the sender with the parent's cookies.
        hrefs = [h for h in notice["attachments"] if ATTACHMENT_RE.match(h or "")]
        for href in hrefs[:MAX_ATTACHMENTS]:
            try:
                disposition = await tab.evaluate(FILE_NAME_JS, self._url(tab, href))
            except Exception:  # noqa: BLE001 - one attachment must not hide the notice
                disposition = ""
            body += f"\nAttachment: {_file_name(disposition) or '(the name is not available)'}"
        if hrefs:
            # After the page content: the notice's sender must not be able to write this line.
            return untrusted(body) + (
                f'\nTo download the attachment, call file_link(kind="notice", id="{notice_id}").'
            )
        return untrusted(body)

    @tool(
        "file_link",
        "Get a one-time download link to a file. Use kind notice for the attachment of a "
        "notice, and kind circular for the PDF of a circular. The link works one time, for a "
        "short time. Download the file with a plain GET request, then read it yourself. The "
        "tool refuses a file that is more than 20 MB.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["notice", "circular"]},
                "id": {"type": "string", "maxLength": 36},
            },
            "required": ["kind", "id"],
            "additionalProperties": False,
        },
    )
    async def file_link(self, page: Page, args: dict[str, Any]) -> FileDownload:
        kind = args["kind"]
        file_id = _check_id(args["id"], f"list_{kind}s")
        tab = await self._portal(page)
        if kind == "circular":
            data, name = await self._circular_file(tab, file_id)
        else:
            try:
                data, name = await self._file(tab, f"/Avisos/DescargarAdjuntos?avisoId={file_id}")
            except NotFound as e:
                raise ToolError(
                    "The notice has no attachment, or no notice has that id. "
                    "Use an id from list_notices."
                ) from e
        return FileDownload(data, name or f"{kind}-{file_id}")

    async def _circular_file(self, tab: Page, circular_id: str) -> tuple[bytes, str]:
        try:
            return await self._file(
                tab, f"/apis/core/InformacionResumen/DescargarArchivo?circularId={circular_id}"
            )
        except NotFound as e:
            raise ToolError("No circular with that id. Use an id from list_circulars.") from e

    @tool(
        "list_circulars",
        "List the circulars of the school year, newest first: date and title. Each line has "
        "an id for read_circular.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    async def list_circulars(self, page: Page, args: dict[str, Any]) -> str:
        circulars = await self.circulars(await self._portal(page))
        if not circulars:
            return "No circulars this school year."
        lines = [circular_line(r) for r in circulars]
        return (f"Circulars of the school year, newest first ({len(lines)}). Read one with "
                "read_circular.\n" + untrusted("\n".join(lines)))  # fmt: skip

    async def circulars(self, tab: Page) -> list[dict[str, Any]]:
        """The circulars of the school year, newest first."""
        rows = await self._json(
            tab, "/apis/core/InformacionResumen/ObtenerCirculares?NumeroElementos=500"
            f"&PersonaId={await self._id(tab, 'student')}&RolBaseId={PARENT_ROLE}&Fecha=",
        )  # fmt: skip
        return sorted(_with_ids(rows), key=lambda r: str(r.get("Fecha")), reverse=True)

    @tool(
        "read_circular",
        "Read a circular by id and give the text of its PDF (the first 50 pages). A file over "
        "20 MB is refused. A scanned PDF has no text.",
        {
            "type": "object",
            "properties": {"id": {"type": "string", "maxLength": 36}},
            "required": ["id"],
            "additionalProperties": False,
        },
    )
    async def read_circular(self, page: Page, args: dict[str, Any]) -> str:
        circular_id = _check_id(args["id"], "list_circulars")
        tab = await self._portal(page)
        data, name = await self._circular_file(tab, circular_id)
        try:
            # Read the PDF in a thread, with a time limit. A crafted PDF can take very long.
            # shortcut: the limit stops the wait, not the thread (Python cannot stop one); the
            # page limit keeps the work small. Use a process if this is ever not enough.
            text = await asyncio.wait_for(asyncio.to_thread(pdf_text, data), PDF_SECONDS)
        except TimeoutError as e:
            raise ToolError("The PDF took too long to read.") from e
        head = f"File: {name}\n" if name else ""
        if not text:
            return untrusted(head + "The PDF has no text. It can be a scan of a printed page.")
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + "\n[truncated]"
        return untrusted(head + text)

    @tool(
        "list_receipts",
        "List the receipts (school fees, meals, activities) of a school year, newest first: "
        "charge date, amount, state (paid, returned, pending), payment type and the concepts, "
        "with the family's balance. The current school year unless you pass school_year "
        "(YYYY-YYYY, for example 2025-2026). pending_only=true omits the paid receipts.",
        {
            "type": "object",
            "properties": {
                "school_year": {"type": "string", "pattern": YEAR_RE},
                "pending_only": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    )
    async def list_receipts(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._portal(page)
        label = args.get("school_year")
        year_id = await self._school_year(tab, label) if label else None
        rows, balance = await self.receipts(tab, year_id)
        if args.get("pending_only"):
            rows = [r for r in rows if not paid(r)]
        which = f"school year {label}" if label else "the current school year"
        lines = [receipt_line(r) for r in rows]
        if balance:
            lines.append(f"Balance: {balance}")
        if not rows:
            none = "pending receipts" if args.get("pending_only") else "receipts"
            return f"No {none} in {which}.\n" + untrusted("\n".join(lines))
        return f"Receipts of {which} ({len(rows)}):\n" + untrusted("\n".join(lines))

    async def _school_year(self, tab: Page, label: str) -> str:
        """The id of a school year ("2025-2026"), from the receipts page."""
        page = await self._call(tab, "/GestionEconomica/MisRecibos", method="POST", kind="form",
                                body={"personaid": await self._id(tab, "student")})  # fmt: skip
        years = await tab.evaluate(YEARS_JS, page)
        for name, year_id in years:
            if name == label and GUID_RE.match(year_id):
                return year_id
        # Only names in the form of a school year: the error text is outside the markers.
        known = ", ".join(n for n, _ in years if re.match(YEAR_RE, n)) or "none"
        raise ToolError(f"No school year {label}. The site has: {known}.")

    async def receipts(
        self, tab: Page, year_id: str | None = None
    ) -> tuple[list[dict[str, Any]], str]:
        """The receipts of a school year (the current one by default), and the balance."""
        year_id = year_id or await self._id(tab, "school_year")
        data = await self._json(
            tab, "/GestionEconomica/MisRecibos/ObtenerDatosMisRecibos"
            f"?CalendarioEscolarId={year_id}&OrdenanteId="
            "&TodosLosRecibos=true&SoloPendientesRecibos=false&MostrarFamilia=true&PersonaId="
            "&FechaCargaAnteriorActual=",
        )  # fmt: skip
        if not isinstance(data, dict):
            return [], ""
        rows = [r for r in data.get("Recibo") or [] if isinstance(r, dict)]
        return rows, one_line(data.get("SaldoPresentacion"))

    @tool(
        "get_timetable",
        "The child's lessons in the week (Monday to Sunday) of a date: day, time, subject and "
        "room, and the school holidays of that week. Covers this week unless you pass date "
        "(YYYY-MM-DD).",
        {
            "type": "object",
            "properties": {"date": {"type": "string", "format": "date", "pattern": DATE_RE}},
            "additionalProperties": False,
        },
    )
    async def get_timetable(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._portal(page)
        day = args.get("date") or await self.today(tab)
        lessons, holidays = await self.week(tab, day)
        days: dict[str, list[str]] = {}
        for when, line in lessons:
            days.setdefault(when, []).append(f"  {line}")
        lines = []
        for when in sorted(days):
            weekday = datetime.strptime(when, "%Y-%m-%d").strftime("%a")
            lines += [f"{when} ({weekday})", *days[when]]
        lines += [f"Holiday: {h}" for h in holidays]
        if not lines:
            return f"No lessons in the week of {day}."
        return f"Timetable of the week of {day}:\n" + untrusted("\n".join(lines))

    async def today(self, tab: Page) -> str:
        """Today on the browser's clock, YYYY-MM-DD."""
        return "{:04d}-{:02d}-{:02d}".format(*await tab.evaluate(NOW_JS))

    async def week(self, tab: Page, day: str) -> tuple[list[tuple[str, str]], list[str]]:
        """The lessons of the week of `day` in time order, as (date, "HH:MM-HH:MM subject
        (room)"), and the holidays of that week."""
        data = await self._json(
            tab, "/Apis/DatosCentro/Agenda/ObtenerAgendaPersonal", method="POST", kind="json",
            body={"fechaHoy": day, "diaSemanaInicio": 1, "diaSemanaFin": 7,
                  "PersonaId": await self._id(tab, "parent"),
                  "AlumnoIdCuandoRolBaseEsTutor": await self._id(tab, "student")},
        )  # fmt: skip
        if not isinstance(data, dict):
            raise ToolError("Educamos sent a timetable in a form the driver does not know.")
        lessons = sorted(
            (e for e in data.get("EventosEscolares") or [] if isinstance(e, dict)),
            key=lambda e: str(e.get("FechaInicio")),
        )
        out = []
        for e in lessons:
            start, end = str(e.get("FechaInicio")), str(e.get("FechaFin"))
            room = one_line(html.unescape(str(e.get("Aula") or "")))
            name = one_line(
                html.unescape(str(e.get("ClaseMateriaNombre") or e.get("NombreActividad") or ""))
            )
            out.append(
                (start[:10], f"{start[11:16]}-{end[11:16]} {name}" + (f" ({room})" if room else ""))
            )
        holidays = sorted({str(h.get("FechaInicio"))[:10] for h in data.get("Festivos") or []
                           if isinstance(h, dict)})  # fmt: skip
        return out, holidays

    async def _open_section(self, tab: Page, path: str) -> dict[str, Any]:
        """A section page as the menu opens it (a form post with the child's id)."""
        fragment = await self._call(
            tab,
            path,
            method="POST",
            kind="form",
            body={"personaid": await self._id(tab, "student")},
        )
        return await tab.evaluate(PAGE_JS, fragment)

    async def _submit(self, tab: Page, form: dict[str, Any], **changes: str) -> dict[str, Any]:
        """Send a page's search form with its own fields and `changes`; the rows and text."""
        fragment = await self._call(tab, form["action"], method="POST", kind="form",
                                    body=form["fields"] | changes)  # fmt: skip
        return await tab.evaluate(FRAGMENT_JS, fragment)

    @tool(
        "list_incidents",
        "List the incidents the teachers recorded for the child (behaviour, absences, lateness, "
        "homework, comments), newest first: date, time, subject, type and the teacher's "
        "comment, with the totals of the year. All of the school year unless you pass term "
        "(1 = the first term).",
        {
            "type": "object",
            "properties": {"term": {"type": "integer", "minimum": 1, "maximum": 6}},
            "additionalProperties": False,
        },
    )
    async def list_incidents(self, page: Page, args: dict[str, Any]) -> str:
        rows, totals, label = await self.incidents(await self._portal(page), args.get("term"))
        lines = [incident_line(cells) for cells in rows]
        # The name of a term is site text too: it goes inside the markers.
        body = f"Incidents of {label}, newest first ({len(lines)}):\n"
        body += "\n".join(lines) if lines else "(none)"
        total = "\n".join(totals)
        return "Incidents:\n" + untrusted(body + (f"\n\n{total}" if total else ""))

    async def incidents(
        self, tab: Page, term: int | None = None
    ) -> tuple[list[list[str]], list[str], str]:
        """The incident rows (cells as the table shows them) of the year or of a term,
        newest first; the totals of the year; and the name of the period."""
        section = await self._open_section(tab, "/Evaluacion/PasarLista/MisIncidencias")
        form = next(
            (f for f in section["forms"] if "BuscarListadoIncidencias" in f["action"]), None
        )
        if form is None:
            raise ToolError("The incidents page has no search form. The site may have changed.")
        terms = [(v, t) for v, t in section["terms"] if v != ZERO_GUID]
        term_id, label = ZERO_GUID, "the school year"
        if term:
            if term > len(terms):
                raise ToolError(f"The school year has {len(terms)} terms.")
            term_id, label = terms[term - 1][0], one_line(terms[term - 1][1])
        # The page's own defaults show only the incidents not seen yet and not justified.
        found = await self._submit(tab, form, EvaluacionId=term_id, MostrarPendientesVer="False",
                                   MostrarSoloNoJustificadas="false", cmbTiposIncidencia="",
                                   Pagina="0", FilasPorPagina="2147483647")  # fmt: skip
        return found["rows"], [one_line(t) for t in section["totals"]], label

    @tool(
        "list_authorizations",
        "List the school outings and activities that need the family's authorization: those "
        "waiting for an answer, those authorized, those not authorized, and those closed without "
        "an answer, each with its date, place and description.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    async def list_authorizations(self, page: Page, args: dict[str, Any]) -> str:
        lists = await self.authorizations(await self._portal(page))
        parts = [f"{label}:\n{text or '(none)'}" for label, text in lists]
        return "Authorizations:\n" + untrusted("\n\n".join(parts))

    async def authorizations(self, tab: Page) -> list[tuple[str, str]]:
        """The four lists of the authorizations page: (label, text; "" when empty)."""
        section = await self._open_section(tab, "/Comunicacion/Autorizaciones/ListadosHome")
        forms = {f["action"].rsplit("/", 1)[-1]: f for f in section["forms"]}
        lists = []
        for name, label in AUTHORIZATION_LISTS:
            if name not in forms:
                raise ToolError("The authorizations page changed: a list is missing.")
            text = (await self._submit(tab, forms[name]))["text"]
            lists.append((label, "" if not text or NONE_RE.match(text) else text[: MAX_TEXT // 4]))
        return lists


def notice_line(r: dict[str, Any]) -> str:
    return (f"- id={r['Id']} | {str(r.get('FechaInicioPublicacion'))[:10]} | "
            f"{'read' if r.get('Leido') else 'unread'} | {one_line(r.get('Anuncio'))}"
            + (" | attachment" if r.get("TieneAdjunto") else ""))  # fmt: skip


def circular_line(r: dict[str, Any]) -> str:
    return f"- id={r['Id']} | {str(r.get('Fecha'))[:10]} | {one_line(r.get('Texto'))}"


def table_date(value: str) -> date | None:
    """A date as the Educamos tables write it (DD/MM/YYYY), or None."""
    try:
        return datetime.strptime(value.strip(), "%d/%m/%Y").date()
    except ValueError:
        return None


def paid(r: dict[str, Any]) -> bool:
    return str(r.get("Estado", "")).lower().startswith("pagad")


def receipt_line(r: dict[str, Any]) -> str:
    concepts = " + ".join(one_line(c.get("NombreConcepto")) for c in r.get("ReciboConcepto") or []
                          if isinstance(c, dict))  # fmt: skip
    fields = ("FechaCargoPresentacion", "Importe", "Estado", "TipoPago")
    return "- " + " | ".join([*(one_line(r.get(f)) for f in fields), concepts])


def incident_line(cells: list[str]) -> str:
    date, time, subject, _class, kind, *comments = [*cells, "", "", "", "", ""][:8]
    comment = " ".join(one_line(c) for c in comments[:2] if c.strip())
    return (f"- {one_line(date)} {one_line(time)} | {one_line(subject)} | {one_line(kind)}"
            + (f" | {comment}" if comment else ""))  # fmt: skip


def _file_name(disposition: str) -> str:
    """The file name of a Content-Disposition header, in the forms Educamos uses:
    filename*=UTF-8''..., filename="=?utf-8?B?...?=" and filename=plain.pdf."""
    if m := re.search(r"filename\*=UTF-8''([^;]+)", disposition, re.I):
        return one_line(unquote(m[1]))
    if m := re.search(r'filename="?([^";]+)"?', disposition, re.I):
        return one_line(str(make_header(decode_header(m[1]))))
    return ""


def pdf_text(data: bytes) -> str:
    """The text of the first pages of a PDF; "" when it has none (a scan)."""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "").strip() for page in reader.pages[:MAX_PDF_PAGES]]
        more = len(reader.pages) > MAX_PDF_PAGES
    except Exception as e:  # noqa: BLE001 - pypdf raises many kinds of error for a bad file
        raise ToolError("The file is not a PDF that can be read.") from e
    text = "\n\n".join(t for t in pages if t)
    if text and more:
        text += f"\n\n[Only the first {MAX_PDF_PAGES} pages.]"
    return text


def _with_ids(rows: Any) -> list[dict[str, Any]]:
    """The rows of a JSON list that have a valid Id; anything else is dropped."""
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict) and GUID_RE.match(str(r.get("Id", "")))]
