"""One-time download links: each works once, for one session, until it expires."""

from __future__ import annotations

from browser_sessions.downloads import MAX_LINKS, TTL_S, Downloads
from browser_sessions.drivers.base import FileDownload

PDF = FileDownload(b"%PDF-1.4 x", "Menú.pdf")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_link_works_once() -> None:
    links = Downloads()
    token = links.put("mail", PDF)
    assert links.take("mail", token) == PDF
    assert links.take("mail", token) is None


def test_a_link_belongs_to_its_session() -> None:
    links = Downloads()
    token = links.put("mail", PDF)
    assert links.take("bank", token) is None
    assert links.take("mail", token) == PDF  # the wrong session did not use it up


def test_a_link_expires() -> None:
    clock = Clock()
    links = Downloads(clock)
    early, late = links.put("mail", PDF), links.put("mail", PDF)
    clock.now += TTL_S - 1
    assert links.take("mail", early) == PDF
    clock.now += 1
    assert links.take("mail", late) is None


def test_the_oldest_link_of_a_session_goes_when_it_has_too_many() -> None:
    links = Downloads()
    other = links.put("bank", PDF)
    tokens = [links.put("mail", PDF) for _ in range(MAX_LINKS + 1)]
    assert links.take("mail", tokens[0]) is None
    assert all(links.take("mail", t) == PDF for t in tokens[1:])
    assert links.take("bank", other) == PDF  # one session cannot push out the links of another


def test_tokens_are_long_and_different() -> None:
    links = Downloads()
    a, b = links.put("mail", PDF), links.put("mail", PDF)
    assert a != b and len(a) >= 40
