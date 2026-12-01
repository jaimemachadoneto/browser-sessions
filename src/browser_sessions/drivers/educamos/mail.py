"""The mail part of Educamos: the school's Microsoft 365 mailbox, in Outlook on the web.

The tools use Outlook's own JSON service from inside the Outlook tab (owa.py),
not the screen. The tools do not reply to all, forward, attach, delete, move, or
open links. New emails (send_message) go only to addresses on the "may send to"
list of the session. Only the owner edits that list. If the list is empty, an agent
that an email tricks can only read mail and reply to the sender of a message.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..base import Driver, LoginRequired, LoginState, ToolError, tool, untrusted
from .common import TEXT_JS, host, one_line
from .owa import Owa, first_message, is_outlook

MAIL_URL = "https://outlook.cloud.microsoft/mail/"
SIGN_IN_HOSTS = ("login.microsoftonline.com", "login.live.com")
# The questions of Microsoft that the service answers, in Spanish, Catalan and English:
# trust the school's Educamos domain, and stay signed in. Nothing else.
KNOWN_PROMPTS = re.compile(
    r"¿Confía en [\w.-]+\.educamos\.com\?|Confieu en [\w.-]+\.educamos\.com\?|"
    r"Trust [\w.-]+\.educamos\.com\?|"
    r"¿Quiere mantener la sesión iniciada\?|Voleu mantenir la sessió iniciada|Stay signed in\?",
)
MAX_PROMPTS = 2

log = logging.getLogger(__name__)

FOLDERS = {
    "inbox": "inbox",
    "sent": "sentitems",
    "archive": "archive",
    "junk": "junkemail",
    "drafts": "drafts",
}
# Focused Inbox splits the inbox into two tabs: Outlook's FocusedViewFilter.
INBOX_TABS = {"focused": 0, "other": 1}

# Outlook's conversation ids are base64-like; anything else never reaches the service.
ID_RE = re.compile(r"^[A-Za-z0-9+/=_-]{1,512}$")

MAX_BODY_CHARS = 30_000
MAX_REPLY_CHARS = 10_000
MAX_RECIPIENTS = 10
MAX_LIST = 200
# list_messages looks back this far unless the agent asks for more (days=0: everything).
DEFAULT_LIST_DAYS = 14
SCHOOL_RULE = (
    "The school only lets a parent's account write to staff it has chosen: mail to anyone "
    "else (other parents, outside addresses) comes back as not delivered."
)

# Dates as the browser shows them (its timezone), with their time in ms for cutoffs.
LOCAL_JS = """(isos) => isos.map(s => {
  const d = new Date(s);
  if (isNaN(d)) return ["", 0];
  const p = n => String(n).padStart(2, "0");
  return [`${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
          `${p(d.getHours())}:${p(d.getMinutes())}`, d.getTime()];
})"""
NOW_MS_JS = "() => Date.now()"

# Message bodies as text: Outlook sends HTML.
BODIES_JS = f"""(bodies) => {{ {TEXT_JS}
  return bodies.map(b => b.type === "HTML"
    ? text(new DOMParser().parseFromString(b.value, "text/html").body) : b.value);
}}"""


def _check_id(message_id: str) -> str:
    if not ID_RE.match(message_id):
        raise ToolError("Invalid message id. Use an id from list_messages or search_messages.")
    return message_id


def _find_body(folder: str, offset: int, size: int, inbox_tab: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ParentFolderId": {
            "__type": "TargetFolderId:#Exchange",
            "BaseFolderId": {"__type": "DistinguishedFolderId:#Exchange", "Id": folder},
        },
        "ConversationShape": {
            "__type": "ConversationResponseShape:#Exchange",
            "BaseShape": "IdOnly",
        },
        "ShapeName": "ReactConversationListView",
        "Paging": {
            "__type": "IndexedPageView:#Exchange",
            "BasePoint": "Beginning",
            "Offset": offset,
            "MaxEntriesReturned": size,
        },
        "ViewFilter": "All",
        "SortOrder": [
            {
                "__type": "SortResults:#Exchange",
                "Order": "Descending",
                "Path": {
                    "__type": "PropertyUri:#Exchange",
                    "FieldURI": "ConversationLastDeliveryTime",
                },
            }
        ],
    }
    if inbox_tab is not None:
        body["FocusedViewFilter"] = INBOX_TABS[inbox_tab]
    return body


def _conversation_body(conversation_id: str) -> dict[str, Any]:
    fields = ("Subject", "From", "ToRecipients", "DateTimeReceived", "UniqueBody")
    return {
        "__type": "GetConversationItemsRequest:#Exchange",
        "Conversations": [
            {
                "__type": "ConversationRequestType:#Exchange",
                "ConversationId": {"__type": "ItemId:#Exchange", "Id": conversation_id},
            }
        ],
        "ItemShape": {
            "__type": "ItemResponseShape:#Exchange",
            "BaseShape": "IdOnly",
            "AdditionalProperties": [
                {"__type": "PropertyUri:#Exchange", "FieldURI": f} for f in fields
            ],
        },
        "ShapeName": "IItemShape",
        "SortOrder": "DateOrderAscending",
        "MaxItemsToReturn": 50,
    }


def _text_body(text: str) -> dict[str, str]:
    return {"__type": "BodyContentType:#Exchange", "BodyType": "Text", "Value": text}


def _person(mailbox: Any) -> tuple[str, str]:
    """(name, address) of a From or recipient entry."""
    box = mailbox.get("Mailbox", mailbox) if isinstance(mailbox, dict) else {}
    return one_line(box.get("Name")), one_line(box.get("EmailAddress")).lower()


class Mail(Driver):
    """The mailbox part: the tools work in the Outlook tab."""

    def __init__(self) -> None:
        super().__init__()
        self._owa = Owa()

    def watch_mail_tabs(self, page: Page) -> None:
        for tab in page.context.pages:
            if not tab.is_closed() and is_outlook(tab.url):
                self._owa.watch(tab)

    async def mail_tab(self, page: Page) -> Page:
        """The Outlook tab: the newest one (Educamos opens the mailbox in a new one), a
        tab on Microsoft's sign-in page, or a new tab on the mailbox."""
        if is_outlook(page.url):
            return page
        tabs = [p for p in page.context.pages if not p.is_closed()]
        for wanted in (is_outlook, lambda url: host(url) in SIGN_IN_HOSTS):
            if found := [p for p in tabs if wanted(p.url)]:
                return found[-1]
        tab = await page.context.new_page()
        self._owa.watch(tab)
        await tab.goto(MAIL_URL, wait_until="domcontentloaded")
        return tab

    async def _outlook(self, page: Page) -> Page:
        tab = await self.mail_tab(page)
        if not is_outlook(tab.url):
            raise LoginRequired
        return tab

    async def sign_in_mail(self, page: Page, url: str) -> None:
        """Open the mailbox through the portal's mail link (url). Microsoft then asks two
        questions: trust the school's domain, and stay signed in. Answer only these two
        questions. At any other page, stop: a person must look at the page."""
        tab = await self.mail_tab(page)
        await tab.goto(url, wait_until="domcontentloaded")
        for answered in range(MAX_PROMPTS + 1):
            try:
                await tab.wait_for_url(lambda u: is_outlook(u) or host(u) in SIGN_IN_HOSTS)
                if is_outlook(tab.url):
                    self._owa.watch(tab)
                    return
                if answered == MAX_PROMPTS:
                    break  # a third question: not one of the two known ones
                button = tab.locator("#idSIButton9")
                await button.wait_for(state="visible", timeout=15_000)
            except PlaywrightError as e:
                raise ToolError("Microsoft did not show the expected sign-in page.") from e
            text = await tab.locator("body").inner_text()
            asks_password = await tab.locator("input[type=password]").count()
            if asks_password or not KNOWN_PROMPTS.search(text):
                raise ToolError(
                    "Microsoft showed a sign-in page that the service does not know. "
                    "Sign in to the mailbox in the live view."
                )
            await button.click()
            await tab.wait_for_load_state("domcontentloaded")
        raise ToolError("Outlook did not open after the sign-in questions.")

    async def mail_state(self, page: Page) -> LoginState:
        tab = await self.mail_tab(page)
        if not is_outlook(tab.url):
            return LoginState.LOGIN_REQUIRED
        try:
            await self._owa.call(tab, "FindConversation", _find_body("inbox", 0, 1, None))
        except LoginRequired:
            return LoginState.LOGIN_REQUIRED
        except ToolError:
            return LoginState.UNKNOWN
        return LoginState.LOGGED_IN

    async def _items(self, tab: Page, conversation_id: str) -> list[dict[str, Any]]:
        """The messages of a conversation, oldest first, each with its text."""
        body = await self._owa.call(
            tab, "GetConversationItems", _conversation_body(conversation_id)
        )
        try:
            item = first_message(body)
        except ToolError as e:
            raise ToolError(
                "That message was not found. Use an id from list_messages or search_messages."
            ) from e
        nodes = (item.get("Conversation") or {}).get("ConversationNodes") or []
        items = [i for n in nodes for i in n.get("Items") or [] if isinstance(i, dict)]
        bodies = [
            {
                "type": (i.get("UniqueBody") or {}).get("BodyType", "Text"),
                "value": (i.get("UniqueBody") or {}).get("Value", ""),
            }
            for i in items
        ]
        texts = await tab.evaluate(BODIES_JS, bodies)
        dates = await tab.evaluate(LOCAL_JS, [i.get("DateTimeReceived", "") for i in items])
        for i, text, (date, _) in zip(items, texts, dates, strict=True):
            i["_text"], i["_date"] = text, date
        return items

    async def _rows(
        self,
        tab: Page,
        rows: list[dict[str, Any]],
        offset: int,
        days: int | None,
        more: bool,
    ) -> str:
        """Conversations as list lines, newest first, cut to the last `days` days."""
        lines, since = await self.conversation_lines(tab, rows, days)
        more = more and len(lines) == len(rows)
        window = f" received since {since}" if since else ""
        if not lines:
            return f"No messages{window}" + (f" after offset {offset}." if offset else ".")
        last = offset + len(lines)
        note = f"Messages {offset + 1}-{last}{window}, newest first."
        if more:
            note += f" More exist: call again with offset={last}."
        return note + "\n" + untrusted("\n".join(lines))

    async def conversation_lines(
        self, tab: Page, rows: list[dict[str, Any]], days: int | None = None
    ) -> tuple[list[str], str]:
        """List lines of conversations (newest first) from the last `days` days, and the
        start of that window as the browser shows it ("" without days)."""
        dates = await tab.evaluate(LOCAL_JS, [str(r.get("LastDeliveryTime", "")) for r in rows])
        since = ""
        if days:
            cutoff = await tab.evaluate(NOW_MS_JS) - days * 86_400_000
            kept = [(r, d) for r, d in zip(rows, dates, strict=True) if d[1] >= cutoff]
            rows, dates = [r for r, _ in kept], [d for _, d in kept]
            since = (await tab.evaluate(LOCAL_JS, [cutoff]))[0][0]
        lines = []
        for r, (date, _) in zip(rows, dates, strict=True):
            senders = ", ".join(one_line(s) for s in r.get("UniqueSenders") or [])
            line = f"- id={(r.get('ConversationId') or {}).get('Id')} | {date or 'date unknown'} | "
            line += f"From: {senders} | {one_line(r.get('ConversationTopic'))}"
            line += " | unread" if r.get("UnreadCount") else ""
            line += " | attachment" if r.get("HasAttachments") else ""
            lines.append(line)
        return lines, since

    async def conversations(
        self, tab: Page, folder: str, offset: int, size: int, inbox_tab: str | None
    ) -> list[dict[str, Any]]:
        """Conversations of a folder (an Outlook folder name), newest first."""
        found = await self._owa.call(
            tab, "FindConversation", _find_body(folder, offset, size, inbox_tab)
        )
        return [r for r in found.get("Conversations") or [] if isinstance(r, dict)]

    async def describe(self, page: Page, tool_name: str, args: dict[str, Any]) -> str:
        if tool_name == "send_message":
            return (
                f"New email to {', '.join(args['to'])}\nSubject: {args['subject']}\n\n"
                f"{args['body']}"
            )
        if tool_name != "reply_to_message":
            return await super().describe(page, tool_name, args)
        # Read the message now to make sure that the id is valid. Then the approver sees the
        # message and the recipient of the reply.
        tab = await self._outlook(page)
        target = await self._reply_target(tab, await self._items(tab, _check_id(args["id"])))
        name, address = _person(target.get("From"))
        text = target["_text"]
        text = text[:3000] + ("\n[...]" if len(text) > 3000 else "")
        return (
            f"Reply to {name} <{address}>\nSubject: {one_line(target.get('Subject'))}\n"
            f"Date: {target['_date']}\n\n{text}\n\n--- The reply ---\n{args['body']}"
        )

    async def _mark_read(self, tab: Page, items: list[dict[str, Any]]) -> None:
        changes = [
            {
                "__type": "ItemChange:#Exchange",
                "ItemId": i["ItemId"],
                "Updates": [
                    {
                        "__type": "SetItemField:#Exchange",
                        "Path": {"__type": "PropertyUri:#Exchange", "FieldURI": "IsRead"},
                        "Item": {"__type": "Message:#Exchange", "IsRead": True},
                    }
                ],
            }
            for i in items
            if isinstance(i.get("ItemId"), dict)
        ]
        if not changes:
            return
        body = await self._owa.call(tab, "UpdateItem", {
            "__type": "UpdateItemRequest:#Exchange",
            "ItemChanges": changes,
            "ConflictResolution": "AlwaysOverwrite",
            "MessageDisposition": "SaveOnly",
            # A read receipt tells the sender that the parent read the message.
            "SuppressReadReceipts": True,
        })  # fmt: skip
        first_message(body)

    async def _reply_target(self, tab: Page, items: list[dict[str, Any]]) -> dict[str, Any]:
        """The last message from someone else: a reply goes to its sender only."""
        mine = await self._owa.owner(tab)
        others = [i for i in items if _person(i.get("From"))[1] != mine]
        if not others:
            raise ToolError(
                "Every message of this conversation is your own. To write again, use send_message."
            )
        return others[-1]

    @tool(
        "mailbox_status",
        "Check whether the mailbox is signed in and usable. Call this first if other tools fail.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    async def mailbox_status(self, page: Page, args: dict[str, Any]) -> str:
        state = await self.mail_state(page)
        if state is LoginState.LOGGED_IN:
            return "Signed in. The mailbox is ready."
        if state is LoginState.LOGIN_REQUIRED:
            return str(LoginRequired())
        return "Signed in, but the mailbox did not answer. Try again in a minute."

    @tool(
        "list_messages",
        "List conversations in a folder, newest first, each with the date of its last message "
        "(YYYY-MM-DD HH:MM, mailbox time), its senders and subject. Each line has an id for "
        "read_message or reply_to_message. Covers the last 14 days unless you pass days (e.g. "
        "days=10, limit=20: the 20 newest from the last 10 days; days=0: all mail). Page "
        "through with offset: the result says the next offset when more exist.",
        {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "enum": list(FOLDERS), "default": "inbox"},
                "inbox_tab": {
                    "type": "string",
                    "enum": list(INBOX_TABS),
                    "description": "Inbox only, when Focused Inbox is on: list only this tab. "
                    "Without it, the whole inbox.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "maximum": 2000, "default": 0},
                "days": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 365,
                    "default": DEFAULT_LIST_DAYS,
                    "description": "Only messages received in the last N days. 0: all mail.",
                },
            },
            "additionalProperties": False,
        },
    )
    async def list_messages(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._outlook(page)
        folder = args.get("folder", "inbox")
        offset, limit = int(args.get("offset", 0)), int(args.get("limit", 20))
        # Filter only when the agent asks for a tab. With Focused Inbox off, a filter can
        # hide mail.
        inbox_tab = args.get("inbox_tab") if folder == "inbox" else None
        rows = await self.conversations(tab, FOLDERS[folder], offset, limit + 1, inbox_tab)
        days = args.get("days", DEFAULT_LIST_DAYS)
        return await self._rows(tab, rows[:limit], offset, days, len(rows) > limit)

    @tool(
        "search_messages",
        "Search the mailbox with Outlook's own search (sender names, subjects, words). "
        "Page through results with offset, like list_messages.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "maximum": 2000, "default": 0},
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 365,
                    "description": "Only messages received in the last N days.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    async def search_messages(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._outlook(page)
        offset, limit = int(args.get("offset", 0)), int(args.get("limit", 20))
        answer = await self._owa.search(
            tab,
            {
                # The service refuses a request id of zeros.
                "Cvid": str(uuid.uuid4()),
                "Scenario": {"Name": "owa.react"},
                "TextDecorations": "Off",
                "EntityRequests": [
                    {
                        "EntityType": "Conversation",
                        "ContentSources": ["Exchange"],
                        "Filter": {
                            "Or": [
                                {"Term": {"DistinguishedFolderName": "msgfolderroot"}},
                                {"Term": {"DistinguishedFolderName": "DeletedItems"}},
                            ]
                        },
                        "From": offset,
                        "Size": limit + 1,
                        "Query": {"QueryString": args["query"]},
                        "Sort": [{"Field": "Time", "SortDirection": "Desc"}],
                    }
                ],
            },
        )
        try:
            results = answer["EntitySets"][0]["ResultSets"][0].get("Results") or []
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            # Do not return "no messages": a changed search service must not look like an
            # empty mailbox.
            shape = sorted(answer) if isinstance(answer, dict) else type(answer).__name__
            log.warning("outlook: an unknown search answer: %s", shape)
            raise ToolError("Outlook's search sent an answer the driver does not know.") from e
        rows = [
            r["Source"]
            for r in results
            if isinstance(r, dict) and isinstance(r.get("Source"), dict)
        ]
        return await self._rows(tab, rows[:limit], offset, args.get("days"), len(rows) > limit)

    @tool(
        "read_message",
        "Open a conversation by id and return its messages as text, oldest first: sender, "
        "date, recipients and body. The messages stay unread unless you pass mark_read: true.",
        {
            "type": "object",
            "properties": {"id": {"type": "string"}, "mark_read": {"type": "boolean"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    )
    async def read_message(self, page: Page, args: dict[str, Any]) -> str:
        conversation_id = _check_id(args["id"])
        tab = await self._outlook(page)
        items = await self._items(tab, conversation_id)
        if args.get("mark_read"):
            await self._mark_read(tab, items)
        parts = []
        for i in items:
            name, address = _person(i.get("From"))
            to = ", ".join(
                f"{n} <{a}>" if n and n.lower() != a else a
                for n, a in map(_person, i.get("ToRecipients") or [])
            )
            parts.append(f"From: {name} <{address}>\nDate: {i['_date']}\nTo: {to}\n\n{i['_text']}")
        subject = one_line(items[0].get("Subject")) if items else ""
        text = f"Subject: {subject}\n\n" + "\n\n---\n\n".join(parts)
        if len(text) > MAX_BODY_CHARS:
            text = text[:MAX_BODY_CHARS] + "\n[truncated]"
        return untrusted(text)

    @tool(
        "reply_to_message",
        "Reply to the sender of the last message from someone else in a conversation (not "
        f"reply-all). Plain text; blank lines separate paragraphs. {SCHOOL_RULE}",
        {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "body": {"type": "string", "minLength": 1, "maxLength": MAX_REPLY_CHARS},
            },
            "required": ["id", "body"],
            "additionalProperties": False,
        },
        side_effect=True,
    )
    async def reply_to_message(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._outlook(page)
        target = await self._reply_target(tab, await self._items(tab, _check_id(args["id"])))
        item = target.get("ItemId") or {}
        if not item.get("Id") or not item.get("ChangeKey"):
            raise ToolError("Outlook did not give the id of the message to reply to.")
        # A reply names the message by its id and its change key (the version of it).
        reference = {"__type": "ItemId:#Exchange", "Id": item["Id"], "ChangeKey": item["ChangeKey"]}
        first_message(
            await self._owa.call(
                tab,
                "CreateItem",
                {
                    "__type": "CreateItemRequest:#Exchange",
                    "MessageDisposition": "SendAndSaveCopy",
                    "Items": [
                        {
                            "__type": "ReplyToItem:#Exchange",
                            "ReferenceItemId": reference,
                            "NewBodyContent": _text_body(args["body"]),
                        }
                    ],
                },
            )
        )
        name, address = _person(target.get("From"))
        return f"Reply sent to {name} <{address}>."

    @tool(
        "send_message",
        "Send a new email (not a reply). Only to addresses the owner has allowed for this "
        f"session; others are refused. Plain text; blank lines separate paragraphs. {SCHOOL_RULE}",
        {
            "type": "object",
            "properties": {
                "to": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 3, "maxLength": 254},
                    "minItems": 1,
                    "maxItems": MAX_RECIPIENTS,
                    "uniqueItems": True,
                },
                "subject": {"type": "string", "minLength": 1, "maxLength": 200},
                "body": {"type": "string", "minLength": 1, "maxLength": MAX_REPLY_CHARS},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
        side_effect=True,
        recipients="to",
    )
    async def send_message(self, page: Page, args: dict[str, Any]) -> str:
        tab = await self._outlook(page)
        first_message(
            await self._owa.call(
                tab,
                "CreateItem",
                {
                    "__type": "CreateItemRequest:#Exchange",
                    "MessageDisposition": "SendAndSaveCopy",
                    "Items": [
                        {
                            "__type": "Message:#Exchange",
                            "Subject": args["subject"],
                            "Body": _text_body(args["body"]),
                            "ToRecipients": [
                                {"__type": "EmailAddress:#Exchange", "EmailAddress": a}
                                for a in args["to"]
                            ],
                        }
                    ],
                },
            )
        )
        return f"Email sent to {', '.join(args['to'])}."
