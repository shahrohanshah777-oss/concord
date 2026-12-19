"""Documents to pages of plain text: PDFs, emails and text files."""

import email
import email.policy
import io
import re
import unicodedata
from email.message import EmailMessage
from pathlib import PurePath

from pypdf import PdfReader
from pypdf.errors import PdfReadError

MEDIA_TYPES = {".pdf": "application/pdf", ".eml": "message/rfc822", ".txt": "text/plain"}

# Our own markers around pages in the prompt. Text that imitates them is neutralised, so a
# document can't close its data section and start writing instructions.
_MARKERS = re.compile(r"<(/?)(document|page)\b", re.IGNORECASE)


class UnreadableError(Exception):
    """Not a document we can read. Trying again won't change that."""


def media_type(filename: str) -> str:
    found = MEDIA_TYPES.get(PurePath(filename).suffix.lower())
    if found is None:
        raise UnreadableError(f"{filename}: only {', '.join(MEDIA_TYPES)} files are read")
    return found


def read_pages(content: bytes, media: str) -> list[str]:
    if media == "application/pdf":
        pages = _pdf_pages(content)
    elif media == "message/rfc822":
        pages = _email_pages(content)
    elif media == "text/plain":
        # A form feed starts a new page, as in the text that pdftotext writes.
        pages = content.decode("utf-8", errors="replace").split("\f")
    else:
        raise UnreadableError(f"unsupported media type {media}")
    pages = [clean(page) for page in pages]
    if not any(pages):
        raise UnreadableError("no text found")
    return pages


def clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return _MARKERS.sub(r"&lt;\1\2", text)


_TYPOGRAPHIC = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"}
)


def for_matching(text: str) -> str:
    """Forgiving about case, spacing, and typographic quotes and dashes."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.translate(_TYPOGRAPHIC)
    return re.sub(r"\s+", " ", text).strip()


def render(pages: list[str]) -> str:
    """The document as the prompt shows it: numbered pages between markers."""
    return "\n".join(f'<page number="{n}">\n{text}\n</page>' for n, text in enumerate(pages, 1))


def _pdf_pages(content: bytes) -> list[str]:
    try:
        return [page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages]
    except (PdfReadError, ValueError) as error:
        raise UnreadableError(f"not a readable PDF: {error}") from error


def _email_pages(content: bytes) -> list[str]:
    """The message on page 1, then the pages of any PDF attachments."""
    message = email.message_from_bytes(content, policy=email.policy.default)
    if not isinstance(message, EmailMessage):
        raise UnreadableError("not an email")
    header = "\n".join(
        f"{name}: {message[name]}" for name in ("From", "Date", "Subject") if message[name]
    )
    body = message.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body is not None else ""
    if body is not None and body.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text)
    pages = [f"{header}\n\n{text}"]
    for part in message.iter_attachments():
        if part.get_content_type() == "application/pdf":
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                pages += _pdf_pages(payload)
    return pages
