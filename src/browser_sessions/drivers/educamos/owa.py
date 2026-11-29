"""Outlook on the web's JSON service, called from inside the signed-in Outlook tab.

Outlook's page calls its service (owa/service.svc, and searchservice for search)
with a bearer token that its own code adds and renews. The client takes the
headers of the page's authorized requests as they go by and sends its own calls
from inside the tab with them. The headers stay in this object: they are never
logged, returned or written anywhere.
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Request

from ..base import LoginRequired, ToolError
from .common import host_in

log = logging.getLogger(__name__)

# The headers of the page that a call needs. The others belong to one request: its
# action, its ids, and x-owa-urlpostdata. That header carries a request body. Then the
# service ignores the real body.
KEEP = (
    "authorization",
    "x-anchormailbox",
    "x-owa-sessionid",
    "x-owa-hosted-ux",
    "x-req-source",
    "x-client-version",
    "x-tenantid",
)
# Shorter than the 30 s that the health check gives a sign-in check.
WAIT_FOR_HEADERS_S = 20
# The token ran out (401, 440), or the service sent the call to the sign-in page (0).
EXPIRED = (0, 401, 440)
OUTLOOK_HOSTS = (
    "outlook.office.com",
    "outlook.office365.com",
    "outlook.cloud.microsoft",
    "outlook.live.com",
)

POST_JS = """async ([url, headers, body]) => {
  const r = await fetch(url, {method: "POST", headers, body, redirect: "manual"});
  if (r.type === "opaqueredirect") return {status: 0, text: ""};
  return {status: r.status, text: await r.text()};
}"""


def is_outlook(url: str) -> bool:
    return host_in(url, OUTLOOK_HOSTS)


def service_url(tab: Page, path: str) -> str:
    p = urlparse(tab.url)
    return f"{p.scheme}://{p.netloc}{path}"


class Owa:
    def __init__(self) -> None:
        self._headers: dict[str, str] | None = None
        self._watched: weakref.WeakSet[Page] = weakref.WeakSet()
        self._fresh = asyncio.Event()
        self._owner = ""
        # Keep a reference to each running task: Python can remove a task that has no
        # reference before the task runs.
        self._reads: set[asyncio.Task[None]] = set()

    async def owner(self, tab: Page) -> str:
        """The owner's address, from Outlook's user settings (the headers only name the
        mailbox by an internal id)."""
        if not self._owner:
            path = "/owa/service.svc?action=GetOwaUserConfiguration&app=Mail"
            settings = await self._post(tab, path, {"action": "GetOwaUserConfiguration"}, "{}")
            address = (settings.get("SessionSettings") or {}).get("UserEmailAddress") \
                if isinstance(settings, dict) else None  # fmt: skip
            if not address:
                raise ToolError("Outlook did not tell the mailbox's own address.")
            self._owner = str(address).lower()
        return self._owner

    def watch(self, tab: Page) -> None:
        if tab in self._watched:
            return
        self._watched.add(tab)
        tab.on("request", self._seen)

    def _seen(self, req: Request) -> None:
        # Only the service of Outlook itself: a bearer header of another site is not its token.
        if not is_outlook(req.url) or "/owa/service.svc" not in req.url:
            return
        task = asyncio.ensure_future(self._take(req))
        self._reads.add(task)
        task.add_done_callback(self._reads.discard)

    async def _take(self, req: Request) -> None:
        try:
            headers = await req.all_headers()
        except PlaywrightError:
            return  # a closed page has no headers to give, and that is not an error
        except Exception:
            log.exception("outlook: could not read the headers of a request")
            return
        if headers.get("authorization", "").lower().startswith("bearer "):
            self._headers = {k: v for k, v in headers.items() if k in KEEP}
            self._fresh.set()

    async def _ready(self, tab: Page, renew: bool = False) -> dict[str, str]:
        """The page's headers. Reloads the tab to make the page send new ones when none
        are known yet or when the service refused the last ones."""
        self.watch(tab)
        if self._headers is not None and not renew:
            return self._headers
        self._headers = None
        self._fresh.clear()
        await tab.reload(wait_until="domcontentloaded")
        try:
            await asyncio.wait_for(self._fresh.wait(), WAIT_FOR_HEADERS_S)
        except TimeoutError as e:
            if not is_outlook(tab.url):
                raise LoginRequired from e
            raise ToolError("The mailbox did not load. Try again in a minute.") from e
        assert self._headers is not None
        return self._headers

    async def _post(self, tab: Page, path: str, extra: dict[str, str], body: str) -> Any:
        for attempt in (1, 2):
            headers = await self._ready(tab, renew=attempt == 2)
            result = await tab.evaluate(
                POST_JS,
                [service_url(tab, path),
                 headers | extra | {"content-type": "application/json; charset=utf-8"}, body],
            )  # fmt: skip
            if result["status"] in EXPIRED:
                continue  # the token ran out: let the page renew it, once
            if result["status"] == 403:
                raise ToolError(
                    "Outlook refused the request (403). The mailbox may not allow it. A new "
                    "sign-in does not help."
                )
            if result["status"] != 200:
                log.warning("outlook: %s on %s answered %s", path.split("?")[0],
                            urlparse(tab.url).hostname, result["status"])  # fmt: skip
                raise ToolError(
                    f"Outlook answered {result['status']}. Try again later; if it goes on, the "
                    "page may have changed."
                )
            try:
                return json.loads(result["text"])
            except ValueError as e:
                raise ToolError("Outlook sent something that is not JSON.") from e
        raise LoginRequired

    async def call(self, tab: Page, action: str, body: dict[str, Any]) -> dict[str, Any]:
        """One action of owa/service.svc. Raises ToolError for an error the service gives."""
        request = {
            "__type": f"{action}JsonRequest:#Exchange",
            "Header": {
                "__type": "JsonRequestHeaders:#Exchange",
                "RequestServerVersion": "V2018_01_08",
            },
            "Body": body,
        }
        answer = await self._post(tab, f"/owa/service.svc?action={action}&app=Mail",
                                  {"action": action}, json.dumps(request))  # fmt: skip
        if not isinstance(answer, dict) or not isinstance(answer.get("Body"), dict):
            raise ToolError("Outlook sent an answer the driver does not know.")
        return answer["Body"]

    async def search(self, tab: Page, request: dict[str, Any]) -> dict[str, Any]:
        answer = await self._post(tab, "/searchservice/api/v2/query?n=1", {}, json.dumps(request))
        if not isinstance(answer, dict):
            raise ToolError("Outlook's search sent an answer the driver does not know.")
        return answer


def first_message(body: dict[str, Any]) -> dict[str, Any]:
    """The first response message of an action; raises ToolError when it is an error."""
    try:
        item = body["ResponseMessages"]["Items"][0]
    except (KeyError, IndexError, TypeError) as e:
        raise ToolError("Outlook sent an answer the driver does not know.") from e
    if item.get("ResponseClass") != "Success":
        raise ToolError(f"Outlook: {item.get('MessageText') or item.get('ResponseCode')}")
    return item
