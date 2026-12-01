"""A stand-in for Outlook on the web's JSON service, served into a test browser.

Like the real one, its page sends authorized requests by itself (its token is a
bearer header that the page's own code adds), and the service refuses a call
without the current token. `expire()` makes the next call get 401, as when the
real token runs out; the page sends the new token after a reload. Shapes are
those of the walk-through of 2026-11-29, with made-up data. Each call is kept
in `calls`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Route

OUTLOOK = "https://outlook.cloud.microsoft"
SIGN_IN = "https://login.microsoftonline.com"
# The link of the school's portal ("Mi correo"): Educamos vouches for the account.
WSFED = (
    "https://sso2.educamos.com/issue/wsfed?wa=wsignin1.0&wtrealm=urn:federation:MicrosoftOnline"
    "&wctx=wa%3dwsignin1.0%26wreply%3dhttps%253a%252f%252foutlook.office365.com%252fowa"
    "%26whr%3dschoolo365.educamos.com"
)
# The two prompts of the real sign-in (2026-11-30), in the words of the es-ES page.
PROMPT = """<!doctype html><html><head><meta charset="utf-8"><title>Iniciar sesión</title></head>
<body><div id="title">TEXT</div>
<input type="button" id="idBtn_Back" value="NO">
<input type="submit" id="idSIButton9" value="YES" onclick="location.href = 'NEXT'"></body></html>"""
ME = "pau@school.example"

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Mail - Outlook</title></head>
<body><div role="search"><input aria-label="Search"></div><div role="listbox"></div>
<script>
  // What the real page does all the time: calls its service with its own token.
  fetch("/owa/service.svc?action=GetFolder&app=Mail", {method: "POST", body: "{}", headers: {
    "authorization": "Bearer TOKEN", "action": "GetFolder", "content-type": "application/json",
    "x-anchormailbox": "PUID:10032002af8364d2@00000000-tenant",
    "x-owa-sessionid": "session-1", "x-req-source": "Mail",
    "x-owa-urlpostdata": "%7B%7D"}});
</script></body></html>"""


class BadRequest(Exception):
    """The service answers 400."""


@dataclass
class Message:
    id: str  # the item id
    sender: str
    address: str
    received: str  # ISO with offset, as Outlook sends it
    body: str  # HTML
    to: str = ME
    change_key: bool = True  # Outlook gives one with each message


@dataclass
class Conversation:
    id: str
    topic: str
    messages: list[Message]
    folder: str = "inbox"
    other: bool = False  # in the "Other" tab of the Focused Inbox
    unread: int = 0


@dataclass
class FakeOutlook:
    conversations: list[Conversation] = field(default_factory=list)
    token: str = "token-1"
    signed_in: bool = True
    calls: list[dict[str, Any]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)  # CreateItem bodies
    updated: list[dict[str, Any]] = field(default_factory=list)  # UpdateItem bodies
    # Ways to fail, as the real service can:
    page_calls: bool = True  # False: the page sends no request, so no headers to take
    status: dict[str, int] = field(default_factory=dict)  # action -> HTTP status
    not_json: set[str] = field(default_factory=set)  # actions that answer with text
    refuse_send: bool = False  # CreateItem answers with an error
    owner: str | None = ME  # the address in the user settings
    search_shape: bool = True  # False: the search answers in a shape the driver does not know
    trust_domain: str = "schoolo365.educamos.com"  # the domain of the first prompt
    unknown_prompt: bool = False  # True: Microsoft asks for a password, a page not known
    password_on_trust: bool = False  # True: the trust page also has a password field
    repeat_trust: bool = False  # True: the trust question comes again and again
    prompts: list[str] = field(default_factory=list)  # the prompts that were answered

    async def install(self, context: BrowserContext) -> None:
        # Nothing else is reached: a test must never talk to the real service.
        await context.route("**/*", lambda route: route.abort())
        await context.route(f"{OUTLOOK}/**", self._serve)
        await context.route(f"{SIGN_IN}/**", self._sign_in)
        await context.route("https://sso2.educamos.com/issue/wsfed**", self._wsfed)

    def expire(self) -> None:
        """The page's token runs out: the next call gets 401 until the page reloads."""
        self.token = f"token-{int(self.token.split('-')[1]) + 1}"

    def actions(self) -> list[str]:
        return [c["action"] for c in self.calls]

    async def _wsfed(self, route: Route) -> None:
        go = f"<script>location.replace('{SIGN_IN}/login.srf?step=trust')</script>"
        await route.fulfill(body=go, content_type="text/html")

    def _prompt(self, text: str, yes: str, no: str, step: str) -> str:
        next_url = f"{SIGN_IN}/login.srf?step={step}"
        return (
            PROMPT.replace("TEXT", text)
            .replace("YES", yes)
            .replace("NO", no)
            .replace("NEXT", next_url)
        )

    async def _sign_in(self, route: Route) -> None:
        step = urlparse(route.request.url).query.removeprefix("step=")
        if step == "trust":
            nxt = "trust" if self.repeat_trust else "kmsi"
            page = self._prompt(f"¿Confía en {self.trust_domain}?", "Continuar", "Cancelar", nxt)
            if self.repeat_trust:
                self.prompts.append("trust")
            if self.password_on_trust:
                page = page.replace('<div id="title">', '<input type="password"><div id="title">')
            if self.unknown_prompt:
                page = PROMPT.replace("TEXT", "Escribir contraseña").replace(
                    "YES", "Iniciar sesión"
                )
                page = page.replace('value="NO"', 'value="Atrás"').replace(
                    'id="title">', 'id="title"><input type="password" id="i0118">'
                )
        elif step == "kmsi":
            self.prompts.append("trust")
            page = self._prompt("¿Quiere mantener la sesión iniciada?", "Sí", "No", "done")
        elif step == "done":
            self.prompts.append("kmsi")
            self.signed_in = True
            page = f"<script>location.replace('{OUTLOOK}/mail/')</script>"
        else:  # the page that asks for an address
            page = "<title>Sign in to your account</title><input type=email id=i0116>"
        await route.fulfill(body=page, content_type="text/html; charset=utf-8")

    async def _serve(self, route: Route) -> None:
        req = route.request
        path = urlparse(req.url).path
        if path.startswith("/mail"):
            if not self.signed_in:
                # Not a 302: Playwright does not route the second step of a redirect, so
                # that step would reach the real sign-in server.
                go = f"<script>location.replace('{SIGN_IN}/login.srf')</script>"
                await route.fulfill(body=go, content_type="text/html")
                return
            page = PAGE.replace("TOKEN", self.token)
            if not self.page_calls:
                page = page.split("<script>")[0] + "</body></html>"
            await route.fulfill(body=page, content_type="text/html; charset=utf-8")
            return
        headers = await req.all_headers()
        action = headers.get("action") or ("search" if path.startswith("/searchservice") else "?")
        self.calls.append({"action": action, "headers": headers, "body": req.post_data})
        if headers.get("authorization") != f"Bearer {self.token}":
            await route.fulfill(status=401, body="")
            return
        if action == "GetFolder":
            await route.fulfill(json={"Body": {"ResponseClass": "Success"}})
            return
        if "x-owa-urlpostdata" in headers:
            # The real service then reads the body from that header and ignores the POST body.
            await route.fulfill(
                status=400, json={"Body": {"ExceptionName": "OwaMethodArgumentException"}}
            )
            return
        if action in self.status:
            await route.fulfill(status=self.status[action], body="")
            return
        if action in self.not_json:
            await route.fulfill(body="<html>Something went wrong</html>", content_type="text/html")
            return
        body = json.loads(req.post_data or "{}")
        answer = getattr(self, f"_{action}", None)
        if answer is None:
            await route.fulfill(status=400, json={"Body": {"ErrorCode": 400}})
            return
        try:
            await route.fulfill(json=answer(body))
        except BadRequest:
            await route.fulfill(status=400, json={"ErrorCode": 400})

    def _summary(self, c: Conversation) -> dict[str, Any]:
        return {
            "ConversationId": {"__type": "ItemId:#Exchange", "Id": c.id},
            "ConversationTopic": c.topic,
            "UniqueSenders": sorted({m.sender for m in c.messages}),
            "LastDeliveryTime": c.messages[-1].received,
            "UnreadCount": c.unread,
            "HasAttachments": False,
            "Preview": c.messages[-1].body[:60],
        }

    def _GetOwaUserConfiguration(self, body: dict[str, Any]) -> dict[str, Any]:
        # The real mailbox names itself by an internal id in its headers; its address is
        # only here.
        return {"SessionSettings": {"UserEmailAddress": self.owner, "UserDisplayName": "Pau"}}

    def _FindConversation(self, body: dict[str, Any]) -> dict[str, Any]:
        b = body["Body"]
        folder = b["ParentFolderId"]["BaseFolderId"]["Id"]
        other = b.get("FocusedViewFilter") == 1
        rows = [
            c
            for c in self.conversations
            if c.folder == folder
            and (folder != "inbox" or "FocusedViewFilter" not in b or c.other == other)
        ]
        rows.sort(key=lambda c: c.messages[-1].received, reverse=True)
        paging = b["Paging"]
        start, size = paging["Offset"], paging["MaxEntriesReturned"]
        page = rows[start : start + size]
        return {
            "Body": {
                "Conversations": [self._summary(c) for c in page],
                "TotalConversationsInView": len(rows),
                "IndexedOffset": start + len(page),
                "ResponseClass": "Success",
                "ResponseCode": "NoError",
            }
        }

    def _GetConversationItems(self, body: dict[str, Any]) -> dict[str, Any]:
        wanted = body["Body"]["Conversations"][0]["ConversationId"]["Id"]
        c = next((c for c in self.conversations if c.id == wanted), None)
        if c is None:
            item = {
                "ResponseClass": "Error",
                "ResponseCode": "ErrorItemNotFound",
                "MessageText": "The specified object was not found in the store.",
            }
        else:
            item = {
                "ResponseClass": "Success",
                "ResponseCode": "NoError",
                "Conversation": {
                    "ConversationId": {"Id": c.id},
                    "ConversationNodes": [
                        {
                            "Items": [
                                {
                                    "ItemId": {
                                        "__type": "ItemId:#Exchange",
                                        "Id": m.id,
                                    }
                                    | ({"ChangeKey": f"ck-{m.id}"} if m.change_key else {}),
                                    "Subject": c.topic,
                                    "From": {
                                        "Mailbox": {"Name": m.sender, "EmailAddress": m.address}
                                    },
                                    "ToRecipients": [{"Name": m.to, "EmailAddress": m.to}],
                                    "DateTimeReceived": m.received,
                                    "UniqueBody": {"BodyType": "HTML", "Value": m.body},
                                }
                            ]
                        }
                        for m in c.messages
                    ],
                },
            }
        return {"Body": {"ResponseMessages": {"Items": [item]}}}

    def _CreateItem(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.refuse_send:
            return {"Body": {"ResponseMessages": {"Items": [{
                "ResponseClass": "Error", "ResponseCode": "ErrorSendAsDenied",
                "MessageText": "The user account which was used to submit this request does "
                               "not have the right to send mail."}]}}}  # fmt: skip
        for item in body["Body"]["Items"]:
            ref = item.get("ReferenceItemId")
            if ref is not None and ref.get("ChangeKey") != f"ck-{ref.get('Id')}":
                # What the real service answers to a reply without the message's change key.
                return {
                    "Body": {
                        "ResponseMessages": {
                            "Items": [
                                {
                                    "ResponseClass": "Error",
                                    "ResponseCode": "ErrorChangeKeyRequired",
                                    "MessageText": "ChangeKey is required for this operation.",
                                }
                            ]
                        }
                    }
                }
        self.sent.append(body["Body"])
        return {
            "Body": {
                "ResponseMessages": {
                    "Items": [{"ResponseClass": "Success", "ResponseCode": "NoError", "Items": []}]
                }
            }
        }

    def _UpdateItem(self, body: dict[str, Any]) -> dict[str, Any]:
        self.updated.append(body["Body"])
        ids = {c["ItemId"]["Id"] for c in body["Body"]["ItemChanges"]}
        for c in self.conversations:
            if any(m.id in ids for m in c.messages):
                c.unread = 0
        ok = {"ResponseClass": "Success", "ResponseCode": "NoError", "Items": []}
        return {"Body": {"ResponseMessages": {"Items": [ok for _ in ids]}}}

    def _search(self, body: dict[str, Any]) -> dict[str, Any]:
        # The real service answers 400 to a request id of zeros (seen 2026-11-29).
        if set(body.get("Cvid", "0").replace("-", "")) <= {"0"}:
            raise BadRequest
        request = body["EntityRequests"][0]
        words = request["Query"]["QueryString"].lower().split()
        hits = [
            c
            for c in self.conversations
            if all(
                w in (c.topic + " " + " ".join(m.body + " " + m.sender for m in c.messages)).lower()
                for w in words
            )
        ]
        hits.sort(key=lambda c: c.messages[-1].received, reverse=True)
        start, size = request["From"], request["Size"]
        results = [
            {"Source": self._summary(c) | {"LastDeliveryTime": _utc(c.messages[-1].received)}}
            for c in hits[start : start + size]
        ]
        if not self.search_shape:
            return {"Results": [], "ApiVersion": "3.0"}
        return {
            "EntitySets": [
                {
                    "ResultSets": [
                        {
                            "Total": len(hits),
                            "Results": results,
                            "MoreResultsAvailable": start + size < len(hits),
                        }
                    ]
                }
            ]
        }


def _utc(local: str) -> str:
    """The search service gives times in UTC ("...Z") where the list gives local times."""
    from datetime import UTC, datetime

    return datetime.fromisoformat(local).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
