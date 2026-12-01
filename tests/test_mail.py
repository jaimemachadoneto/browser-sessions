"""The mail part of the educamos driver, against tests/fake_outlook.py.

Each test calls a tool as an agent does and looks at the text it returns, or at
what the fake Outlook received.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
from playwright.async_api import Browser, Page

from browser_sessions.drivers import LoginRequired, LoginState, ToolError
from browser_sessions.drivers.base import UNTRUSTED_NOTE
from browser_sessions.drivers.educamos import EducamosDriver
from tests.fake_outlook import (
    ME,
    OUTLOOK,
    SIGN_IN,
    WSFED,
    Conversation,
    FakeOutlook,
    Message,
)

pytestmark = pytest.mark.anyio

LINE = re.compile(r"^- id=(\S+) \| (\S+ \S+) \| (.*)$", re.M)


def conversation(
    n: int, day: int, *, sender: str = "Anna Puig", address: str = "", **kw: Any
) -> Conversation:
    msg = Message(
        f"item-{n}",
        sender,
        address or f"teacher{n}@school.example",
        f"2026-11-{day:02d}T09:{n:02d}:00+01:00",
        f"<p>Bon dia famílies, missatge {n}.</p>",
    )
    return Conversation(f"conv-{n}", f"Topic {n}", [msg], **kw)


@pytest.fixture
def outlook() -> FakeOutlook:
    sortida = Conversation(
        "conv-sortida",
        "Sortida divendres 4/12",
        [
            Message(
                "item-a",
                "Anna Puig",
                "apuig@school.example",
                "2026-11-27T14:02:00+01:00",
                "<p>Bon dia,</p><p>Divendres anem a <b>Can Pla</b>.<br>Cal portar esmorzar.</p>",
            ),
            Message(
                "item-b",
                "Pau Serra",
                ME,
                "2026-11-27T18:30:00+01:00",
                "<p>Gràcies!</p>",
                to="apuig@school.example",
            ),
        ],
        unread=1,
    )
    return FakeOutlook(
        conversations=[
            sortida,
            conversation(1, 20),
            conversation(2, 10, other=True),
            conversation(3, 3),
            conversation(4, 26, folder="sentitems", sender="Pau Serra", address=ME),
        ]
    )


@pytest.fixture
async def page(browser: Browser, outlook: FakeOutlook) -> AsyncIterator[Page]:
    context = await browser.new_context(timezone_id="Europe/Madrid")
    await outlook.install(context)
    page = await context.new_page()
    await page.goto(f"{OUTLOOK}/mail/")
    yield page
    await context.close()


async def call(page: Page, tool: str, **args: Any) -> str:
    text = await EducamosDriver().call(page, tool, args)
    assert isinstance(text, str)
    return text


def ids(text: str) -> list[str]:
    return [m[1] for m in LINE.finditer(text)]


async def test_mailbox_status(page: Page) -> None:
    assert "ready" in await call(page, "mailbox_status")
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_signed_out(page: Page, outlook: FakeOutlook) -> None:
    await page.goto(f"{SIGN_IN}/login.srf")
    assert await EducamosDriver().login_state(page) is LoginState.LOGIN_REQUIRED
    with pytest.raises(LoginRequired):
        await call(page, "list_messages")


async def test_list_messages_of_the_inbox(page: Page) -> None:
    text = await call(page, "list_messages", days=0)
    # The whole inbox, newest first, with the local date, the senders and the subject.
    assert ids(text) == ["conv-sortida", "conv-1", "conv-2", "conv-3"]
    assert (
        "- id=conv-sortida | 2026-11-27 18:30 | From: Anna Puig, Pau Serra | "
        "Sortida divendres 4/12 | unread" in text
    )
    assert UNTRUSTED_NOTE in text


async def test_list_messages_pages_with_offset(page: Page) -> None:
    first = await call(page, "list_messages", days=0, limit=2)
    assert ids(first) == ["conv-sortida", "conv-1"]
    assert "offset=2" in first
    second = await call(page, "list_messages", days=0, limit=2, offset=2)
    assert ids(second) == ["conv-2", "conv-3"]
    assert "More exist" not in second


async def test_list_messages_of_the_last_days(page: Page) -> None:
    # Only mail from the last 14 days by default, on the browser's clock.
    await page.clock.set_fixed_time("2026-11-29T12:00:00+01:00")
    text = await call(page, "list_messages")
    assert ids(text) == ["conv-sortida", "conv-1"]
    assert "since 2026-11-15" in text


async def test_list_messages_of_one_tab_of_the_focused_inbox(page: Page) -> None:
    focused = await call(page, "list_messages", days=0, inbox_tab="focused")
    assert ids(focused) == ["conv-sortida", "conv-1", "conv-3"]
    assert ids(await call(page, "list_messages", days=0, inbox_tab="other")) == ["conv-2"]


async def test_list_messages_of_the_sent_folder(page: Page) -> None:
    assert ids(await call(page, "list_messages", days=0, folder="sent")) == ["conv-4"]


async def test_the_token_stays_in_the_service(page: Page, outlook: FakeOutlook) -> None:
    text = await call(page, "list_messages", days=0)
    assert outlook.token not in text
    # The driver's own calls carry the page's token, and not the header with a body.
    (find,) = [c for c in outlook.calls if c["action"] == "FindConversation"]
    assert find["headers"]["authorization"] == f"Bearer {outlook.token}"
    assert "x-owa-urlpostdata" not in find["headers"]


async def test_an_expired_token_is_renewed(page: Page, outlook: FakeOutlook) -> None:
    driver = EducamosDriver()
    await driver.call(page, "list_messages", {"days": 0})
    outlook.expire()
    text = await driver.call(page, "list_messages", {"days": 0})
    assert isinstance(text, str)
    assert ids(text) == ["conv-sortida", "conv-1", "conv-2", "conv-3"]


async def test_the_mailbox_tab_opens_when_there_is_none(
    browser: Browser, outlook: FakeOutlook
) -> None:
    context = await browser.new_context()
    await outlook.install(context)
    page = await context.new_page()  # the Educamos tab, say; no Outlook tab yet
    text = await call(page, "list_messages", days=0)
    assert ids(text) == ["conv-sortida", "conv-1", "conv-2", "conv-3"]
    assert any(p.url.startswith(OUTLOOK) for p in context.pages)
    await context.close()


async def test_read_message(page: Page) -> None:
    text = await call(page, "read_message", id="conv-sortida")
    assert "Subject: Sortida divendres 4/12" in text
    assert "From: Anna Puig <apuig@school.example>" in text
    assert "Date: 2026-11-27 14:02" in text
    assert "Divendres anem a Can Pla.\nCal portar esmorzar." in text
    assert text.index("Can Pla") < text.index("Gràcies!")
    assert UNTRUSTED_NOTE in text


async def test_read_message_leaves_the_conversation_unread(
    page: Page, outlook: FakeOutlook
) -> None:
    await call(page, "read_message", id="conv-sortida")
    assert "UpdateItem" not in outlook.actions()
    assert "| unread" in await call(page, "list_messages")


async def test_read_message_marks_the_conversation_read_when_asked(
    page: Page, outlook: FakeOutlook
) -> None:
    text = await call(page, "read_message", id="conv-sortida", mark_read=True)
    assert "Can Pla" in text
    [update] = outlook.updated
    assert update["SuppressReadReceipts"] is True  # the sender gets no read receipt
    changes = update["ItemChanges"]
    assert [c["ItemId"]["Id"] for c in changes] == ["item-a", "item-b"]
    assert all(c["Updates"][0]["Item"]["IsRead"] is True for c in changes)
    assert "| unread" not in await call(page, "list_messages")


async def test_read_message_of_an_unknown_id(page: Page) -> None:
    with pytest.raises(ToolError, match="list_messages"):
        await call(page, "read_message", id="conv-none")


@pytest.mark.parametrize("bad", ["", "a b", 'x"]', "../x", "x" * 600])
async def test_read_message_refuses_an_id_that_is_not_one(page: Page, bad: str) -> None:
    with pytest.raises(ToolError, match="Invalid message id"):
        await call(page, "read_message", id=bad)


async def test_search_messages(page: Page, outlook: FakeOutlook) -> None:
    text = await call(page, "search_messages", query="Can Pla")
    assert ids(text) == ["conv-sortida"]
    # The search service gives UTC; the list shows the browser's time, as everywhere.
    assert "2026-11-27 18:30" in text
    (search,) = [c for c in outlook.calls if c["action"] == "search"]
    assert json.loads(search["body"])["EntityRequests"][0]["Query"]["QueryString"] == "Can Pla"


async def test_search_messages_with_nothing_found(page: Page) -> None:
    assert "No messages" in await call(page, "search_messages", query="piscina")


async def test_send_message(page: Page, outlook: FakeOutlook) -> None:
    text = await call(
        page,
        "send_message",
        to=["tutor@school.example"],
        subject="Tutoria",
        body="Bon dia,\n\nPodem parlar dijous?",
    )
    assert "tutor@school.example" in text
    (sent,) = outlook.sent
    assert sent["MessageDisposition"] == "SendAndSaveCopy"
    (item,) = sent["Items"]
    assert item["Subject"] == "Tutoria"
    assert item["Body"] == {
        "__type": "BodyContentType:#Exchange",
        "BodyType": "Text",
        "Value": "Bon dia,\n\nPodem parlar dijous?",
    }
    assert [r["EmailAddress"] for r in item["ToRecipients"]] == ["tutor@school.example"]


async def test_reply_goes_to_the_last_message_from_someone_else(
    page: Page, outlook: FakeOutlook
) -> None:
    text = await call(page, "reply_to_message", id="conv-sortida", body="D'acord, gràcies.")
    assert "Anna Puig" in text
    (sent,) = outlook.sent
    assert sent["MessageDisposition"] == "SendAndSaveCopy"
    (item,) = sent["Items"]
    # Not the owner's own last message: the teacher's, so the reply goes to her only.
    assert item["__type"] == "ReplyToItem:#Exchange"
    assert item["ReferenceItemId"]["Id"] == "item-a"
    assert item["ReferenceItemId"]["ChangeKey"] == "ck-item-a"
    assert item["NewBodyContent"]["Value"] == "D'acord, gràcies."


async def test_reply_to_a_conversation_with_only_own_messages(page: Page) -> None:
    with pytest.raises(ToolError, match="send_message"):
        await call(page, "reply_to_message", id="conv-4", body="Hola")


async def test_the_approver_sees_the_message_a_reply_answers(page: Page) -> None:
    text = await EducamosDriver().describe(
        page, "reply_to_message", {"id": "conv-sortida", "body": "D'acord."}
    )
    assert "Reply to Anna Puig <apuig@school.example>" in text
    assert "Divendres anem a Can Pla." in text
    assert "D'acord." in text


async def test_the_approver_sees_who_a_new_email_goes_to(page: Page) -> None:
    text = await EducamosDriver().describe(
        page, "send_message", {"to": ["tutor@school.example"], "subject": "Tutoria", "body": "Hola"}
    )
    assert "tutor@school.example" in text and "Tutoria" in text


def test_the_send_tools_tell_the_school_rule() -> None:
    for name in ("send_message", "reply_to_message"):
        assert "staff" in EducamosDriver.tools[name].description


# What the service can do wrong, and what the agent then reads.


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not wait 20 s for headers that never come."""
    monkeypatch.setattr("browser_sessions.drivers.educamos.owa.WAIT_FOR_HEADERS_S", 1)


async def test_outlook_answers_an_error(page: Page, outlook: FakeOutlook) -> None:
    outlook.status["FindConversation"] = 500
    with pytest.raises(ToolError, match="Outlook answered 500"):
        await call(page, "list_messages", days=0)


async def test_outlook_refuses_the_request(page: Page, outlook: FakeOutlook) -> None:
    # A refusal is not an expired sign-in: say so, and do not tell the agent to sign in.
    outlook.status["FindConversation"] = 403
    with pytest.raises(ToolError, match="refused") as caught:
        await call(page, "list_messages", days=0)
    assert not isinstance(caught.value, LoginRequired)


async def test_outlook_answers_with_something_that_is_not_json(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.not_json.add("GetConversationItems")
    with pytest.raises(ToolError, match="not JSON"):
        await call(page, "read_message", id="conv-sortida")


async def test_the_mailbox_page_does_not_load(
    browser: Browser, outlook: FakeOutlook, quick: None
) -> None:
    outlook.page_calls = False
    context = await browser.new_context()
    await outlook.install(context)
    page = await context.new_page()
    await page.goto(f"{OUTLOOK}/mail/")
    with pytest.raises(ToolError, match="did not load"):
        await call(page, "list_messages", days=0)
    assert "did not answer" in await call(page, "mailbox_status")
    await context.close()


async def test_a_search_answer_the_driver_does_not_know(page: Page, outlook: FakeOutlook) -> None:
    outlook.search_shape = False
    with pytest.raises(ToolError, match="does not know"):
        await call(page, "search_messages", query="Can Pla")


async def test_outlook_refuses_to_send(page: Page, outlook: FakeOutlook) -> None:
    outlook.refuse_send = True
    with pytest.raises(ToolError, match="^Outlook: .*right to send"):
        await call(page, "send_message", to=["t@school.example"], subject="Hola", body="Hola")
    with pytest.raises(ToolError, match="^Outlook: "):
        await call(page, "reply_to_message", id="conv-sortida", body="Hola")


async def test_a_reply_without_the_change_key_is_not_sent(page: Page, outlook: FakeOutlook) -> None:
    outlook.conversations[0].messages[0].change_key = False
    with pytest.raises(ToolError, match="did not give the id"):
        await call(page, "reply_to_message", id="conv-sortida", body="Hola")
    assert outlook.sent == []


async def test_no_reply_when_the_mailbox_does_not_tell_its_address(
    page: Page, outlook: FakeOutlook
) -> None:
    # Without it, the driver could take the owner's own message for someone else's.
    outlook.owner = None
    with pytest.raises(ToolError, match="own address"):
        await call(page, "reply_to_message", id="conv-sortida", body="Hola")
    assert outlook.sent == []


async def test_the_mail_sign_in_answers_the_two_known_prompts(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.signed_in = False
    await page.goto(f"{SIGN_IN}/login.srf")
    await EducamosDriver().sign_in_mail(page, WSFED)
    assert outlook.prompts == ["trust", "kmsi"] and outlook.signed_in
    assert await EducamosDriver().login_state(page) is LoginState.LOGGED_IN


async def test_an_unknown_microsoft_page_stops_the_mail_sign_in(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.signed_in, outlook.unknown_prompt = False, True
    await page.goto(f"{SIGN_IN}/login.srf")
    with pytest.raises(ToolError, match="does not know"):
        await EducamosDriver().sign_in_mail(page, WSFED)
    assert outlook.prompts == [] and not outlook.signed_in


async def test_the_mail_sign_in_does_not_trust_a_domain_of_another_site(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.signed_in, outlook.trust_domain = False, "evil.example"
    await page.goto(f"{SIGN_IN}/login.srf")
    with pytest.raises(ToolError, match="does not know"):
        await EducamosDriver().sign_in_mail(page, WSFED)
    assert outlook.prompts == []


async def test_a_known_question_with_a_password_field_stops_the_mail_sign_in(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.signed_in, outlook.password_on_trust = False, True
    await page.goto(f"{SIGN_IN}/login.srf")
    with pytest.raises(ToolError, match="does not know"):
        await EducamosDriver().sign_in_mail(page, WSFED)
    assert outlook.prompts == []


async def test_the_mail_sign_in_answers_at_most_two_questions(
    page: Page, outlook: FakeOutlook
) -> None:
    outlook.signed_in, outlook.repeat_trust = False, True
    await page.goto(f"{SIGN_IN}/login.srf")
    with pytest.raises(ToolError, match="did not open"):
        await EducamosDriver().sign_in_mail(page, WSFED)
    assert len(outlook.prompts) <= 3  # the page shows 3 times at most: 2 answers
