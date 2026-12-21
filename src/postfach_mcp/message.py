"""Pure conversion between MIME messages and tool-friendly structures.

No network, no state — everything here is a function from values to values,
which is what makes the interesting logic of this server trivially testable.

Two security properties live here and must survive any refactoring:

- Incoming mail is untrusted input. It is only ever copied into structured
  return fields, never interpreted.
- Outgoing draft headers are built exclusively from validated values;
  `ensure_header_safe` rejects CR/LF and control characters, so header
  injection through tool arguments is not possible.
"""

from __future__ import annotations

import html as html_escaping
import re
from collections.abc import Sequence
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP, EmailPolicy
from email.utils import formatdate, make_msgid, parseaddr
from html.parser import HTMLParser
from typing import Any

MAX_BODY_CHARS = 50_000

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def ensure_header_safe(value: str, field: str) -> str:
    """Reject values that could smuggle extra headers into a message."""
    if _CONTROL_CHARS.search(value):
        raise ValueError(f"invalid characters in header field '{field}'")
    return value


def parse_address(raw: str, field: str) -> Address:
    """Parse 'Name <user@host>' or a bare address, rejecting anything odd."""
    ensure_header_safe(raw, field)
    name, addr = parseaddr(raw)
    if not addr or "@" not in addr:
        raise ValueError(f"invalid email address in '{field}': {raw!r}")
    try:
        return Address(display_name=name, addr_spec=addr)
    except (ValueError, IndexError) as err:
        raise ValueError(f"invalid email address in '{field}': {raw!r}") from err


# -- Reading ----------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """HTML to plain text: block tags become line breaks, script/style
    content is dropped, link targets stay visible next to their text so a
    reader (human or model) can spot where a link really points."""

    BLOCK = {
        "p", "div", "br", "li", "ul", "ol", "tr", "table",
        "blockquote", "h1", "h2", "h3", "h4", "h5", "h6",
    }  # fmt: skip
    # Not "head": its end tag may be omitted, which would hide the whole body,
    # and everything in it that carries text is listed here anyway.
    SKIP = {"script", "style", "title", "template"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0
        self._href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self._skip_depth += 1
            return
        if tag == "a":
            self._end_link()
            self._href = dict(attrs).get("href")
            self._link_text = []
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "a":
            self._end_link()
        if tag in self.BLOCK:
            self.parts.append("\n")

    def close(self) -> None:
        super().close()
        self._end_link()

    def _end_link(self) -> None:
        """Browsers end a link at `</a>`, the next `<a>` or the end of the
        document; its target must become visible in all three cases."""
        text = "".join(self._link_text).strip()
        href = self._href or ""
        self._href = None
        if href and href not in text and not href.startswith("#"):
            self.parts.append(f" ({href})")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._href is not None:
            self._link_text.append(data)
        self.parts.append(data)


def html_to_text(html: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    text = "".join(extractor.parts).replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return collapsed.strip()


def _header(msg: Any, name: str) -> str | None:
    values = msg.headers.get(name.lower()) or ()
    return _encodable(values[0].strip()) if values else None


def _encodable(value: str) -> str:
    """Replace lone surrogates, which raw 8-bit headers and some charsets
    produce and which would make the whole JSON response fail."""
    return value.encode("utf-8", "replace").decode("utf-8")


def _sender(msg: Any) -> str:
    # imap-tools raises on malformed encoded words. One such mail must not
    # take down the listing of its folder, so the raw header steps in.
    try:
        values = getattr(msg, "from_values", None)
        return _encodable(values.full if values else msg.from_)
    except (ValueError, MessageError):
        return _header(msg, "from") or ""


def _subject(msg: Any) -> str:
    try:
        return _encodable(msg.subject)
    except (ValueError, MessageError):
        return _header(msg, "subject") or ""


def threading_headers(msg: Any) -> tuple[str | None, list[str]]:
    """In-Reply-To and References for a reply to `msg`, per RFC 5322:
    the parent's Message-ID becomes In-Reply-To and is appended to the
    parent's References chain."""
    message_id = _header(msg, "message-id")
    if not message_id:
        return None, []
    parent_refs = _header(msg, "references")
    return message_id, (parent_refs.split() if parent_refs else []) + [message_id]


def summarize(msg: Any) -> dict[str, Any]:
    """The list/search view: enough to decide whether to read a message."""
    return {
        "uid": str(msg.uid),
        "date": msg.date.isoformat() if msg.date else None,
        "from": _sender(msg),
        "subject": _subject(msg),
        "seen": "\\Seen" in msg.flags,
        # Not `size`: listings fetch headers only, and that attribute is
        # the length of what was fetched.
        "size": msg.size_rfc822,
    }


def pick_headers(msg: Any, names: Sequence[str]) -> dict[str, list[str]]:
    """The requested headers of a message, copied but never interpreted.

    Values stay lists because headers like Received legitimately repeat;
    absent headers are simply left out."""
    picked: dict[str, list[str]] = {}
    for name in names:
        values = msg.headers.get(name.lower()) or ()
        if values:
            picked[name] = [_encodable(value.strip()) for value in values]
    return picked


def full(msg: Any, folder: str, max_body_chars: int = MAX_BODY_CHARS) -> dict[str, Any]:
    """The reading view: headers, one body text, attachment metadata only."""
    try:
        return _full(msg, folder, max_body_chars)
    except (ValueError, MessageError) as err:
        raise ValueError(f"message uid {msg.uid} cannot be decoded (malformed encoding)") from err


def _full(msg: Any, folder: str, max_body_chars: int) -> dict[str, Any]:
    body = msg.text or ""
    source = "text"
    if not body.strip() and (msg.html or "").strip():
        body = html_to_text(msg.html)
        source = "html_converted"
    truncated = len(body) > max_body_chars
    references = _header(msg, "references")
    return {
        "uid": str(msg.uid),
        "folder": folder,
        "date": msg.date.isoformat() if msg.date else None,
        "from": _sender(msg),
        "to": [_encodable(a) for a in msg.to],
        "cc": [_encodable(a) for a in msg.cc],
        "reply_to": [_encodable(a) for a in msg.reply_to],
        "subject": _subject(msg),
        "message_id": _header(msg, "message-id"),
        "in_reply_to": _header(msg, "in-reply-to"),
        "references": references.split() if references else [],
        "body": {
            "source": source,
            "text": _encodable(body[:max_body_chars]),
            "truncated": truncated,
        },
        "attachments": [
            {
                "filename": _encodable(a.filename),
                "content_type": _encodable(a.content_type),
                "size": a.size,
            }
            for a in msg.attachments
        ],
        "seen": "\\Seen" in msg.flags,
    }


# -- Writing ----------------------------------------------------------------


class _DraftPolicy(EmailPolicy):
    """SMTP policy that never encodes message ids.

    The stock policy RFC 2047-encodes any word that does not fit on a line.
    That is right for a subject, but an encoded message id matches nothing
    and the reply falls out of its thread. These headers fold only between
    ids, one per line."""

    def fold(self, name: str, value: Any) -> str:
        if name.lower() in ("in-reply-to", "references") and value.isascii():
            return f"{name}: " + f"{self.linesep} ".join(value.split()) + self.linesep
        return super().fold(name, value)

    def fold_binary(self, name: str, value: Any) -> bytes:
        if name.lower() in ("in-reply-to", "references") and value.isascii():
            return self.fold(name, value).encode("ascii")
        return super().fold_binary(name, value)


# CRLF line endings, as the IMAP APPEND literal requires; the default policy
# would send bare LF and rely on server tolerance.
DRAFT_POLICY = _DraftPolicy(linesep=SMTP.linesep)


def resolve_sender(requested: str | None, allowed: Sequence[str]) -> str:
    """Pick the sender identity for a draft from the configured allowlist.

    `allowed` holds the configured identities, the first one being the
    default. A requested sender must match one of them by address
    (case-insensitive, display name ignored) — and what is returned is the
    configured entry, display name included, so the From header is always
    built from configuration, never from free-text tool input."""
    if requested is None:
        return allowed[0]
    addr = parse_address(requested, "from").addr_spec.lower()
    for entry in allowed:
        if parse_address(entry, "from").addr_spec.lower() == addr:
            return entry
    allowed_specs = ", ".join(parse_address(entry, "from").addr_spec for entry in allowed)
    raise ValueError(f"sender not allowed: {requested!r} (allowed: {allowed_specs})")


def body_as_html(body: str) -> str:
    """The plain-text body as a minimal HTML alternative.

    Escaped first, then every line break made explicit as <br> inside one
    <div> — verified against Spark, whose HTML-based composer collapses
    the line breaks of plain-text drafts and flattens <p> and <div>
    paragraph spacing, but renders <br><br> as a blank line."""
    text = html_escaping.escape(body).replace("\r\n", "\n").replace("\r", "\n")
    return "<div>" + text.replace("\n", "<br>") + "</div>"


def build_draft(
    *,
    from_address: str,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    html_alternative: bool = False,
) -> EmailMessage:
    """Build an RFC-822 draft. Threading headers are the caller's choice;
    Message-ID and Date are always set so the draft is complete.

    With `html_alternative` the plain text stays the first part and an
    HTML rendering of the same text is added, for clients whose composer
    cannot display plain-text drafts faithfully."""
    msg = EmailMessage()
    sender = parse_address(from_address, "from")
    msg["From"] = sender
    msg["To"] = [parse_address(raw, "to") for raw in to]
    if cc:
        msg["Cc"] = [parse_address(raw, "cc") for raw in cc]
    if bcc:
        msg["Bcc"] = [parse_address(raw, "bcc") for raw in bcc]
    msg["Subject"] = ensure_header_safe(subject, "subject")
    msg["Date"] = formatdate(localtime=True)
    # The sender's domain, not the local hostname: a default make_msgid()
    # would write the machine's internal name into the mailbox.
    msg["Message-ID"] = make_msgid(domain=sender.domain)
    if in_reply_to:
        msg["In-Reply-To"] = ensure_header_safe(in_reply_to, "in_reply_to")
    if references:
        msg["References"] = " ".join(ensure_header_safe(ref, "references") for ref in references)
    msg.set_content(body)
    if html_alternative:
        msg.add_alternative(body_as_html(body), subtype="html")
    return msg
