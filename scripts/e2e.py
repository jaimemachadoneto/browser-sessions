"""End-to-end test of an educamos session, over MCP exactly as an agent sees it.

    python scripts/e2e.py --url http://localhost:8080/school-mail/mcp --token bws_...

Read-only by default. With --reply it also tests replying, but only to a
message you send yourself first (subject given by --reply-subject), and only
after you type SEND: the reply is a real email. With --send-to ADDRESS it sends
one new email to ADDRESS (which must be on the session's "may send to" list),
also only after SEND.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from dataclasses import dataclass, field

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROW = re.compile(r"^- id=(\S+) \| (.*)$", re.M)
EXPECTED_TOOLS = {
    "mailbox_status",
    "list_messages",
    "search_messages",
    "read_message",
    "reply_to_message",
    "send_message",
    "list_notices",
    "read_notice",
    "list_circulars",
    "read_circular",
    "file_link",
    "list_receipts",
    "get_timetable",
    "list_incidents",
    "list_authorizations",
    "educamos_overview",
}


@dataclass
class Report:
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def record(self, step: str, ok: bool, detail: str = "") -> bool:
        self.results.append((step, ok, detail))
        mark = "\033[32mPASS\033[0m" if ok else "\033[31mFAIL\033[0m"
        print(f"[{mark}] {step}" + (f": {detail}" if detail else ""))
        return ok

    def summary(self) -> int:
        failed = [r for r in self.results if not r[1]]
        print(f"\n{len(self.results) - len(failed)}/{len(self.results)} steps passed")
        return 1 if failed else 0


async def call(session: ClientSession, tool: str, **args: object) -> tuple[bool, str]:
    t0 = time.monotonic()
    result = await session.call_tool(tool, args)
    text = "\n".join(c.text for c in result.content if c.type == "text")
    print(f"    ({tool} took {time.monotonic() - t0:.1f}s)")
    return not result.isError, text


async def ask(prompt: str) -> str:
    # Off the event loop, so the MCP connection stays serviced while you take your time.
    return await asyncio.to_thread(input, prompt)


def rows(text: str) -> list[tuple[str, str]]:
    return ROW.findall(text)


def show(text: str, limit: int = 600) -> None:
    body = text if len(text) <= limit else text[:limit] + " …"
    print("    " + body.replace("\n", "\n    "))


# These words in the list lines describe the row, not the message.
ROW_LABELS = {
    "collapsed",
    "expanded",
    "pinned",
    "replied",
    "forwarded",
    "unread",
    "flagged",
    "microsoft",
    "outlook",
    "attachments",
}


def default_query(with_ids: list[tuple[str, str]]) -> str:
    """A real word from the newest message, to search for."""
    for _, summary in with_ids:
        for word in re.findall(r"[^\W\d_]{4,}", summary):
            if word.lower() not in ROW_LABELS:
                return word
    return "a"


async def run(args: argparse.Namespace) -> int:
    report = Report()
    headers = {"Authorization": f"Bearer {args.token}"}
    admin_view = re.sub(r"/([^/]+)/mcp/?$", r"/admin/sessions/\1/view", args.url)

    async with (
        httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(180, connect=10)) as http,
        streamable_http_client(args.url, http_client=http) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()

        tools = {t.name for t in (await session.list_tools()).tools}
        report.record("tools listed", EXPECTED_TOOLS <= tools, ", ".join(sorted(tools)))

        while True:
            ok, text = await call(session, "mailbox_status")
            if ok and text.startswith("Signed in."):
                report.record("mailbox signed in", True)
                break
            print(f"    {text}")
            if args.non_interactive:
                report.record("mailbox signed in", False, "not signed in")
                return report.summary()
            await ask(f"\n  Sign in at {admin_view}, then press Enter to check again… ")

        ok, text = await call(session, "educamos_overview")
        # The overview gives a result when a section fails. Count that case as a failure here.
        failed = re.search(r"^unavailable: ", text, re.M)
        report.record("overview", ok and "Unread mail:" in text and not failed)
        show(text)

        ok, text = await call(session, "list_messages", folder="inbox", limit=10)
        inbox = rows(text)
        # An empty window is a quiet mailbox, not a failure; the full list below
        # shows whether there is mail at all.
        report.record(
            "list inbox", ok, f"{len(inbox)} messages" + ("" if inbox else " in the last 14 days")
        )
        cutoff14 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 14 * 86400))
        report.record(
            "list defaults to the last 14 days",
            "received since" in text and all(s[:10] >= cutoff14 for _, s in inbox),
        )
        show(text)

        # Get a longer list. Then page 2 below can use it for a comparison.
        ok, text = await call(session, "list_messages", folder="inbox", limit=60, days=0)
        many = rows(text)
        report.record("list 60", ok and len(many) >= len(inbox), f"{len(many)} messages")
        listed = inbox or many[:10]
        with_ids = [r for r in listed if r[0] != "(none)"]
        report.record("inbox rows have ids", bool(with_ids), f"{len(with_ids)}/{len(listed)}")
        ok, text = await call(session, "list_messages", folder="inbox", limit=10, offset=10, days=0)
        page2 = rows(text)
        report.record(
            "page 2 (offset 10) continues page 1",
            ok and [r[0] for r in page2] == [r[0] for r in many[10:20]],
            f"{len(page2)} messages",
        )
        if len(many) > 30:
            far_id, far_summary = many[-1]
            ok, text = await call(session, "read_message", id=far_id)
            report.record(
                f"read message #{len(many)}",
                ok and "PAGE CONTENT" in text,
                far_summary[:60],
            )

        # Date filter: the 20 newest from the last 10 days, each with a real date.
        ok, text = await call(session, "list_messages", folder="inbox", days=10, limit=20)
        recent = rows(text)
        dates = [s.split(" | ")[0] for _, s in recent]
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 10 * 86400))
        report.record(
            "last 10 days, 20 newest",
            ok
            and all(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", d) for d in dates)
            and all(d[:10] >= cutoff for d in dates)
            and dates == sorted(dates, reverse=True),
            f"{len(recent)} messages: " + (f"{dates[-1]} .. {dates[0]}" if dates else "none"),
        )
        show(text, 900)

        ok, text = await call(session, "list_messages", folder="inbox", inbox_tab="other", limit=60)
        report.record("list inbox Other tab", ok, f"{len(rows(text))} messages")

        ok, text = await call(session, "list_messages", folder="sent", limit=3)
        report.record("list sent", ok, f"{len(rows(text))} messages")

        if with_ids:
            # Listing Sent moved the page; read_message only sees the current list.
            await call(
                session, "list_messages", folder="inbox", limit=10, days=0 if not inbox else 14
            )
            ok, text = await call(session, "read_message", id=with_ids[0][0])
            report.record(
                "read newest message",
                ok and "PAGE CONTENT" in text and len(text) > 200,
                f"{len(text)} chars",
            )
            show(text)

        query = args.search or default_query(with_ids)
        ok, text = await call(session, "search_messages", query=query, limit=5)
        report.record(f"search {query!r}", ok and bool(rows(text)), f"{len(rows(text))} results")

        ok, text = await call(session, "read_message", id="not-in-the-list")
        report.record("unknown id is refused", not ok, text[:80])
        ok, text = await call(session, "read_message", id='x"] , [role=button')
        report.record("malformed id is refused", not ok, text[:80])

        if args.reply:
            await test_reply(session, args, report)
        if args.send_to:
            await test_send(session, args, report)

    return report.summary()


async def test_reply(session: ClientSession, args: argparse.Namespace, report: Report) -> None:
    subject = args.reply_subject
    print(
        f"\n  Reply test. From an address you own, send an email to this mailbox with "
        f"the subject {subject!r}."
    )
    if not args.non_interactive:
        await ask("  Press Enter once it has arrived… ")
    ok, text = await call(session, "search_messages", query=subject, limit=5)
    matches = [r for r in rows(text) if subject.lower() in r[1].lower() and r[0] != "(none)"]
    if not report.record("test message found", ok and bool(matches), f"{len(matches)} matches"):
        return
    message_id, summary = matches[0]
    print(f"\n  Will reply to: {summary}")
    if args.non_interactive:
        report.record("reply", True, "skipped: needs a person to type SEND")
        return
    if (await ask("  Type SEND to send a real reply, anything else to skip: ")).strip() != "SEND":
        report.record("reply", True, "skipped by you")
        return
    body = (
        "Automated end-to-end test of browser-sessions.\n\n"
        f"Sent at {time.strftime('%Y-%m-%d %H:%M:%S')}. Please ignore."
    )
    ok, text = await call(session, "reply_to_message", id=message_id, body=body)
    ok, text = await approved(session, args, report, "reply", ok, text)
    report.record("reply sent", ok, text[:100])
    if ok:
        await asyncio.sleep(5)
        ok, text = await call(session, "list_messages", folder="sent", limit=5)
        found = any(subject.lower() in s.lower() for _, s in rows(text))
        report.record("reply is in Sent", ok and found)


async def test_send(session: ClientSession, args: argparse.Namespace, report: Report) -> None:
    subject = f"bws e2e new email {time.strftime('%Y-%m-%d %H:%M:%S')}"
    print(f"\n  New email test: will send {subject!r} to {args.send_to}.")
    if args.non_interactive:
        report.record("new email", True, "skipped: needs a person to type SEND")
        return
    if (await ask("  Type SEND to send a real email, anything else to skip: ")).strip() != "SEND":
        report.record("new email", True, "skipped by you")
        return
    body = "Automated end-to-end test of browser-sessions (send_message).\n\nPlease ignore."
    ok, text = await call(session, "send_message", to=[args.send_to], subject=subject, body=body)
    ok, text = await approved(session, args, report, "new email", ok, text)
    report.record("new email sent", ok, text[:100])
    if ok:
        await asyncio.sleep(5)
        ok, text = await call(session, "list_messages", folder="sent", limit=5)
        found = any(subject.lower() in s.lower() for _, s in rows(text))
        report.record("new email is in Sent", ok and found)


async def approved(
    session: ClientSession, args: argparse.Namespace, report: Report, what: str, ok: bool, text: str
) -> tuple[bool, str]:
    """When the session requires approval the call only queued: say where to approve
    it and wait for the decision. Otherwise the call's own result."""
    if not (ok and (queued := re.search(r"request #(\d+)", text))):
        return ok, text
    report.record(f"{what} queued for approval", True, f"request #{queued[1]}")
    approvals = re.sub(r"/[^/]+/mcp/?$", "/admin/approvals", args.url)
    print(f"\n  Approve request #{queued[1]} at {approvals} (or reject it to stop here).")
    return await wait_for_decision(session, int(queued[1]))


async def wait_for_decision(session: ClientSession, request_id: int) -> tuple[bool, str]:
    """Poll approval_status until the owner decides; True once the reply went out."""
    deadline = time.monotonic() + 15 * 60
    while time.monotonic() < deadline:
        ok, text = await call(session, "approval_status", request_id=request_id)
        # "still waiting" for the owner, then "is being sent" while the browser works.
        if not ok or not ("still waiting" in text or "being sent" in text):
            return ok and "approved and sent" in text, text
        await asyncio.sleep(5)
    return False, f"request #{request_id} was not decided within 15 minutes"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--url", default=os.environ.get("BWS_E2E_URL"), help="the session's MCP URL")
    p.add_argument("--token", default=os.environ.get("BWS_E2E_TOKEN"), help="its bearer token")
    p.add_argument("--search", help="search query (default: a word from the newest message)")
    p.add_argument("--reply", action="store_true", help="also test reply_to_message")
    p.add_argument("--reply-subject", default="bws e2e test")
    p.add_argument("--send-to", help="also test send_message, to this address (yours)")
    p.add_argument("--non-interactive", action="store_true", help="never prompt (CI)")
    args = p.parse_args()
    if not args.url or not args.token:
        p.error("--url and --token (or BWS_E2E_URL and BWS_E2E_TOKEN) are required")
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
