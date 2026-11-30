"""A stand-in for a school's Educamos site, served into a test page with page.route.

It answers the calls the driver makes in the shapes the real site used in the
walk-through of 2026-11-29 (JSON fields, HTML fragments), with made-up data.
Each call it gets is kept in `requests`, so a test can check what was sent.
When the real site changes and the driver follows, change this file to match.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from playwright.async_api import Page, Route

from tests.fake_outlook import WSFED

SCHOOL = "https://school.educamos.com"
SSO = "https://sso2.educamos.com"
STUDENT = "11111111-2222-3333-4444-555555555555"
PARENT = "66666666-7777-8888-9999-000000000000"
Query = dict[str, list[str]]
Answer = tuple[Any, ...]  # status, content type, body[, headers]
LAST_YEAR = "99999999-bbbb-cccc-dddd-eeeeeeeeeeee"
SCHOOL_YEAR = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

# As the real page (2026-11-30): the Microsoft 365 links are a JSON object in the page, with
# "&" written as \u0026. The first one is a template, not a link.
TEMPLATE = (
    "https://sso2.educamos.com/issue/wsfed?wa=wsignin1.0\\u0026wtrealm=urn:federation:"
    "MicrosoftOnline\\u0026wctx=wa%3dwsignin1.0%26wreply%3dUrlSitio%26whr%3dDominioInstitucion"
)
HOME = f"""<!doctype html><html><head><title>Educamos - Home</title></head><body>
<nav aria-label="menú superior"><a href="/">home</a></nav>
<img data-url="/Imagen/CargarImagen?propietarioImagen={PARENT}&amp;tipo=1" alt="imagen usuario">
<input type="hidden" id="hdnCalendarioUsuarioActual" value="{SCHOOL_YEAR}">
<div data-parametros="{{&quot;NumeroElementos&quot;:3,
  &quot;PersonaId&quot;:&quot;{PARENT}&quot;,&quot;RolBaseId&quot;:null}}"></div>
<div data-parametros="{{&quot;NumeroElementos&quot;:3,
  &quot;PersonaId&quot;:&quot;{STUDENT}&quot;,&quot;RolBaseId&quot;:null}}"></div>
<input type="hidden" id="urlsO365" value="{{&quot;Plantilla&quot;:&quot;{TEMPLATE}&quot;,
  &quot;Owa&quot;:&quot;{WSFED.replace("&", "\\u0026")}&quot;,
  &quot;TeamsO365&quot;:&quot;{TEMPLATE.replace("UrlSitio", "teams")}&quot;}}">
<p>Marta</p></body></html>"""

TERMS = {
    "cccc0001-0000-0000-0000-000000000001": "1a Avaluació (1r d'Educació Primària B)",
    "cccc0002-0000-0000-0000-000000000002": "2a Avaluació (1r d'Educació Primària B)",
}
ZERO = "00000000-0000-0000-0000-000000000000"
TERM_OPTIONS = "".join(f'<option value="{k}">{v}</option>' for k, v in TERMS.items())
INCIDENTS_PAGE = f"""<!doctype html><html><head><meta charset="utf-8">
<title>Incidencias</title></head>
<body><form action="/Evaluacion/PasarLista/BuscarListadoIncidenciasHome" method="post">
<input type="hidden" name="PersonaId" value="{STUDENT}">
<select name="EvaluacionId" id="EvaluacionId">
<option value="{ZERO}">Ver todas</option>{TERM_OPTIONS}</select>
<input type="hidden" name="MostrarPendientesVer" value="True">
<select name="cmbTiposIncidencia"><option value="">Seleccione tipo de incidencia</option></select>
<input type="checkbox" name="MostrarSoloNoJustificadas" value="true" checked>
<input type="hidden" name="MostrarSoloNoJustificadas" value="false">
<input type="hidden" name="Pagina" value="0"><input type="hidden" name="FilasPorPagina" value="10">
</form>
<h6>Total anual</h6>Total comportament positiu: 1 Total comportament negatiu: 1
</body></html>"""
AUTHORIZATION_LISTS = (
    "BuscarListadoNoAutorizadas",
    "BuscarListadoAutorizadas",
    "BuscarListadoActNoAutorizadas",
    "BuscarListadoActividadesSinRespuesta",
)
AUTHORIZATIONS_PAGE = (
    '<!doctype html><html><head><meta charset="utf-8"><title>Autorizaciones</title></head><body>'
    + "".join(f'<form action="/Comunicacion/Autorizaciones/{a}" method="post">'
              f'<input type="hidden" name="PersonaId" value="{STUDENT}">'
              '<input type="hidden" name="Nombre" value="Marta"></form>'
              for a in AUTHORIZATION_LISTS)
    + "</body></html>"
)  # fmt: skip

# As the real page (2026-11-30): a consent banner, and a form that a script sends.
SIGN_IN = """<!doctype html><html><head><title>Educamos</title></head><body>
<div role="dialog" aria-label="Gestió del consentiment" id="consent" hidden
  style="position:fixed;inset:0;background:#fff">
  <button>Configura</button><button>Refusar i tancar</button><button>Accepta</button>
</div>
<main><form id="f" method="post" action="/Autenticacion/Acceder?ReturnUrl=%2f">
<label for="NombreUsuario">Nom d’usuari</label><input id="NombreUsuario" name="NombreUsuario">
<label for="Clave">Contrasenya</label><input id="Clave" name="Clave" type="password">
<button type="button" id="btnAcceder"
  onclick="if (window.consentDone) document.getElementById('f').submit()">Accedeix</button>
<p id="error">ERROR</p></form></main>
<script>document.querySelectorAll("#consent button").forEach(b =>
  b.onclick = () => { document.getElementById("consent").remove(); window.consentDone = true; });
// As the real banner: it shows after the form, and covers it.
setTimeout(() => document.getElementById("consent")?.removeAttribute("hidden"), CONSENT_MS);
</script></body></html>"""


@dataclass
class Notice:
    id: str
    title: str
    start: str  # ISO date the notice is shown from
    days: int = 1  # the month view lists a notice once for each day it is shown
    read: bool = False
    text: str = ""
    attachment: str = ""  # the file name of its attachment ("": none)


@dataclass
class Circular:
    id: str
    title: str
    date: str  # ISO date
    pdf: bytes
    file_name: str = "circular.pdf"


def make_pdf(text: str) -> bytes:
    """A one-page PDF that shows `text` (or nothing, like a scan without text)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, obj)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


@dataclass
class FakeEducamos:
    signed_in: bool = True
    credentials: tuple[str, str] = ("pau.serra", "correct-password")
    sign_ins: list[tuple[str, str]] = field(default_factory=list)  # what the form sent
    consent_ms: int = 0  # when the cookie banner shows
    home: str = HOME
    notices: list[Notice] = field(default_factory=list)
    circulars: list[Circular] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)
    last_year_receipts: list[dict[str, Any]] = field(default_factory=list)
    balance: str = "0,00 €"
    lessons: list[dict[str, Any]] = field(default_factory=list)
    holidays: list[str] = field(default_factory=list)  # ISO dates
    # (term id, cells as the table shows them: date, time, subject, class, type, comment...)
    incidents: list[tuple[str, list[str]]] = field(default_factory=list)
    # list name (one of AUTHORIZATION_LISTS) -> HTML of the activities in it
    authorizations: dict[str, str] = field(default_factory=dict)
    broken: set[str] = field(default_factory=set)  # paths that answer 500
    requests: list[dict[str, Any]] = field(default_factory=list)

    async def install(self, page: Page) -> None:
        # Nothing else is reached: a test must never talk to the real site. (Routes run
        # newest first, so this one only gets what the two below do not take.)
        await page.route("**/*", lambda route: route.abort())
        await page.route(f"{SCHOOL}/**", self._school)
        await page.route(f"{SSO}/**", self._sso)

    def sent(self, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] == path]

    def _sign_in_page(self, error: str = "") -> str:
        return SIGN_IN.replace("ERROR", error).replace("CONSENT_MS", str(self.consent_ms))

    async def _sso(self, route: Route) -> None:
        req = route.request
        if req.method == "POST":
            form = {k: v[0] for k, v in parse_qs(req.post_data or "").items()}
            self.sign_ins.append((form.get("NombreUsuario", ""), form.get("Clave", "")))
            if self.sign_ins[-1] == self.credentials:
                self.signed_in = True
                # As the real site: a page whose script goes on to the school's site.
                go = f'<script>location.href = "{SCHOOL}/Home/IndexPadres"</script>'
                await route.fulfill(body=go, content_type="text/html; charset=utf-8")
                return
            page = self._sign_in_page("Usuari o contrasenya incorrectes")
            await route.fulfill(body=page, content_type="text/html; charset=utf-8")
            return
        await route.fulfill(body=self._sign_in_page(), content_type="text/html; charset=utf-8")

    async def _school(self, route: Route) -> None:
        req = route.request
        url = urlparse(req.url)
        body: Any = req.post_data
        if body and "json" in (req.headers.get("content-type") or ""):
            body = json.loads(body)
        elif body:
            body = {k: v[0] for k, v in parse_qs(body).items()}
        self.requests.append(
            {"method": req.method, "path": url.path, "query": parse_qs(url.query), "body": body}
        )
        if not self.signed_in:
            sign_in = f"{SSO}/Autenticacion/Acceder?ReturnUrl=%2f"
            if req.is_navigation_request():
                # The browser follows a 302 of a page load past the routes, to the real site.
                go = f'<script>location.href = "{sign_in}"</script>'
                await route.fulfill(body=go, content_type="text/html; charset=utf-8")
                return
            await route.fulfill(status=302, headers={"location": sign_in})
            return
        if url.path in self.broken:
            await route.fulfill(status=500, body='"Nullable object must have a value."',
                                content_type="application/json")  # fmt: skip
            return
        handler = ROUTES.get((req.method, url.path))
        if handler is None:
            await route.fulfill(status=404, body="not found")
            return
        status, content_type, payload, *headers = handler(self, body, parse_qs(url.query))
        await route.fulfill(status=status, body=payload, content_type=content_type,
                            headers=headers[0] if headers else None)  # fmt: skip

    def _home(self, body: Any, query: Query) -> Answer:
        return 200, "text/html; charset=utf-8", self.home

    def _gtm(self, body: Any, query: Query) -> Answer:
        return 200, "application/json", json.dumps({"etapa": "EP"})

    def _notices(self, body: Any, query: Query) -> Answer:
        if body.get("AlumnoIdCuandoRolBaseEsTutor") != STUDENT:
            return 500, "application/json", '"Nullable object must have a value."'
        month = f"{body['Year']:04d}-{body['Mes']:02d}"
        rows = []
        for n in self.notices:
            if not n.start.startswith(month):
                continue
            day = int(n.start[8:10])
            for d in range(n.days):
                rows.append({
                    "Id": n.id, "Anuncio": n.title, "Leido": n.read, "TieneAdjunto": n.attachment,
                    "FechaInicioPublicacion": f"{month}-{day + d:02d}T00:00:00",
                    "FechaFinPublicacion": None, "TextoAviso": None, "AvisoAdjunto": [],
                })  # fmt: skip
        return 200, "application/json", json.dumps(rows)

    def _notice(self, body: Any, query: Query) -> Answer:
        notice = next((n for n in self.notices if n.id == body.get("idSeleccion")), None)
        if notice is None or body.get("personaHijoId") != STUDENT:
            empty = '<input id="Id" type="hidden" value="00000000-0000-0000-0000-000000000000">'
            return (
                200,
                "text/html; charset=utf-8",
                f"<div>{empty}<div id='AvisoDetalleHome'> </div></div>",
            )
        if body.get("marcarLeido") != "false":
            notice.read = True
        href = f"/Avisos/DescargarAdjuntos?avisoId={notice.id}"
        link = f'<a href="{href}">Descargar el archivo adjunto.</a>' if notice.attachment else ""
        html = (f'<div><input id="Id" type="hidden" value="{notice.id}">'
                f'<input id="Anuncio" type="hidden" value="{notice.title}">'
                f'<div id="AvisoDetalleHome"><p>{notice.text}</p></div>'
                f'<div class="adjunto-aviso-detalle">{link}</div></div>')  # fmt: skip
        return 200, "text/html; charset=utf-8", html

    def _circulars(self, body: Any, query: Query) -> Answer:
        if query.get("PersonaId") != [STUDENT] or query.get("RolBaseId") not in (["3"], ["4"]):
            return 500, "application/json", '"Nullable object must have a value."'
        rows = [{"Id": c.id, "Fecha": f"{c.date}T00:00:00", "Texto": c.title, "Activo": True,
                 "Destacado": False,
                 "Url": f"/apis/core/InformacionResumen/DescargarArchivo?circularId={c.id}"}
                for c in sorted(self.circulars, key=lambda c: c.date, reverse=True)]  # fmt: skip
        return 200, "application/json", json.dumps(rows)

    def _circular_file(self, body: Any, query: Query) -> Answer:
        circular = next((c for c in self.circulars if [c.id] == query.get("circularId")), None)
        if circular is None:  # the real site answers 400, not 404, for an unknown circular
            return 400, "text/html; charset=utf-8", "<h1>Error</h1>"
        disposition = f"attachment; filename*=UTF-8''{quote(circular.file_name)}"
        return 200, "application/octet-stream", circular.pdf, {"content-disposition": disposition}

    def _receipts(self, body: Any, query: Query) -> Answer:
        year = (query.get("CalendarioEscolarId") or [""])[0]
        if year == LAST_YEAR:
            rows, balance = self.last_year_receipts, "0,00 €"
        elif year == SCHOOL_YEAR:
            rows, balance = self.receipts, self.balance
        else:
            return 500, "application/json", '"Nullable object must have a value."'
        return 200, "application/json", json.dumps({"Recibo": rows, "SaldoPresentacion": balance})

    def _receipts_page(self, body: Any, query: Query) -> Answer:
        # The page lists the school years in its search form, newest first.
        years = (f'<option value="{SCHOOL_YEAR}" selected>2026-2027</option>'
                 f'<option value="{LAST_YEAR}">2025-2026</option>')  # fmt: skip
        page = ('<!doctype html><html><head><meta charset="utf-8"></head><body><form>'
                f'<input type="hidden" name="PersonaId" value="{STUDENT}">'
                f'<select name="CalendarioEscolarId">{years}</select>'
                "</form></body></html>")  # fmt: skip
        return 200, "text/html; charset=utf-8", page

    def _notice_file(self, body: Any, query: Query) -> Answer:
        notice = next((n for n in self.notices if [n.id] == query.get("avisoId")), None)
        if notice is None or not notice.attachment:
            return 404, "text/html; charset=utf-8", "<h1>Error</h1>"
        disposition = f"attachment; filename*=UTF-8''{quote(notice.attachment)}"
        return 200, "application/octet-stream", make_pdf("x"), {"content-disposition": disposition}

    def _agenda(self, body: Any, query: Query) -> Answer:
        if body.get("PersonaId") != PARENT or body.get("AlumnoIdCuandoRolBaseEsTutor") != STUDENT:
            return 500, "application/json", '"Nullable object must have a value."'
        return 200, "application/json", json.dumps({
            "FechaInicio": f"{body['fechaHoy']}T00:00:00",
            "EventosEscolares": self.lessons,
            "EventosPersonales": [],
            "Festivos": [{"FechaInicio": f"{d}T00:00:00", "FechaFin": f"{d}T00:00:00"}
                         for d in self.holidays],
        })  # fmt: skip

    def _incidents_page(self, body: Any, query: Query) -> Answer:
        return 200, "text/html; charset=utf-8", INCIDENTS_PAGE

    def _incidents(self, body: Any, query: Query) -> Answer:
        empty = "<table><tbody></tbody></table>No hay resultados para el listado."
        # The page's own defaults show only what is new and unjustified: none here.
        if body.get("PersonaId") != STUDENT or body.get("MostrarPendientesVer") != "False" \
                or body.get("MostrarSoloNoJustificadas") != "false":  # fmt: skip
            return 200, "text/html; charset=utf-8", empty
        term = body.get("EvaluacionId")
        rows = [cells for t, cells in self.incidents if term in (ZERO, t)]
        if not rows:
            return 200, "text/html; charset=utf-8", empty
        trs = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>" for cells in rows)
        head = "<thead><tr><th>Fecha</th><th>Hora</th><th>Materia</th></tr></thead>"
        return 200, "text/html; charset=utf-8", f"<table>{head}<tbody>{trs}</tbody></table>"

    def _authorizations_page(self, body: Any, query: Query) -> Answer:
        return 200, "text/html; charset=utf-8", AUTHORIZATIONS_PAGE

    def _authorization_list(self, name: str, body: Any) -> Answer:
        if body.get("PersonaId") != STUDENT or body.get("Nombre") != "Marta":
            return 500, "text/html; charset=utf-8", "Error"
        html = self.authorizations.get(name) or "<p>No hay actividades en esta lista</p>"
        return 200, "text/html; charset=utf-8", html


def lesson(start: str, end: str, subject: str, room: str | None = None) -> dict[str, Any]:
    """A lesson as ObtenerAgendaPersonal gives it: ISO start and end, the subject, the room."""
    return {"FechaInicio": start, "FechaFin": end, "ClaseMateriaNombre": subject, "Aula": room,
            "ClaseNombre": "1r d&#39;Educació Primària B"}  # fmt: skip


def receipt(date: str, amount: str, state: str, *concepts: str) -> dict[str, Any]:
    """A receipt as ObtenerDatosMisRecibos gives it (only the fields the driver reads)."""
    return {
        "ReciboId": f"r-{date}", "FechaCargoPresentacion": date, "Importe": amount,
        "Estado": state, "TipoPago": "Banco",
        "ReciboConcepto": [{"NombreConcepto": c, "Estado": state} for c in concepts],
    }  # fmt: skip


ROUTES = {
    ("GET", "/Home/IndexPadres"): FakeEducamos._home,
    ("GET", "/"): FakeEducamos._home,
    ("GET", "/Home/ObtenerEtapaCursoGTM"): FakeEducamos._gtm,
    ("POST", "/Apis/Comunicacion/Avisos/ObtenerAvisosPorMes"): FakeEducamos._notices,
    ("POST", "/Comunicacion/Avisos/AvisoHome"): FakeEducamos._notice,
    ("GET", "/apis/core/InformacionResumen/ObtenerCirculares"): FakeEducamos._circulars,
    ("GET", "/apis/core/InformacionResumen/DescargarArchivo"): FakeEducamos._circular_file,
    ("GET", "/GestionEconomica/MisRecibos/ObtenerDatosMisRecibos"): FakeEducamos._receipts,
    ("POST", "/GestionEconomica/MisRecibos"): FakeEducamos._receipts_page,
    ("GET", "/Avisos/DescargarAdjuntos"): FakeEducamos._notice_file,
    ("POST", "/Apis/DatosCentro/Agenda/ObtenerAgendaPersonal"): FakeEducamos._agenda,
    ("POST", "/Evaluacion/PasarLista/MisIncidencias"): FakeEducamos._incidents_page,
    ("POST", "/Evaluacion/PasarLista/BuscarListadoIncidenciasHome"): FakeEducamos._incidents,
    ("POST", "/Comunicacion/Autorizaciones/ListadosHome"): FakeEducamos._authorizations_page,
    **{("POST", f"/Comunicacion/Autorizaciones/{name}"):
       (lambda self, body, query, name=name: self._authorization_list(name, body))
       for name in AUTHORIZATION_LISTS},
}  # fmt: skip
