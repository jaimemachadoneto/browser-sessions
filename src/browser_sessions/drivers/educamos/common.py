"""Code that the portal part and the mail part both use."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

# Keep the paragraphs and line breaks, so that the text reads as the page shows it.
TEXT_JS = """function text(el) {
  if (!el) return "";
  const copy = el.cloneNode(true);
  copy.querySelectorAll("br").forEach(b => b.replaceWith("\\n"));
  copy.querySelectorAll("p, div, li, tr, h1, h2, h3, h4, h5, h6").forEach(b => b.append("\\n"));
  return copy.textContent.replace(/[ \\t\\u00a0]+/g, " ")
    .replace(/\\n\\s*\\n\\s*/g, "\\n\\n").trim();
}"""


def host(url: str) -> str:
    return urlparse(url).hostname or ""


def host_in(url: str, hosts: tuple[str, ...]) -> bool:
    """Whether the host of `url` is one of `hosts`, or a subdomain of one."""
    name = host(url)
    return any(name == h or name.endswith("." + h) for h in hosts)


def one_line(value: Any) -> str:
    """Return site text as one short line. A list line must never become two lines."""
    return re.sub(r"\s+", " ", str(value or "")).strip()[:300]
