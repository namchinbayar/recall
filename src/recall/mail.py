"""Save what is mailed to recall's own address.

The online server gets one address (the Worker in deploy/cloudflare receives the mail and hands
the whole message here). What a mail turns into:

- Its text becomes a note, titled by the subject. A forwarded mail is kept as it arrived.
- A mail whose whole text is one link saves the page behind the link, as `recall add <url>` does.
- Each attachment becomes a source of its own: a PDF or text file by what it says, anything else
  (a photo, a spreadsheet) by its name and the mail it came with, so it can still be found. The
  file itself goes back to the Worker, which keeps it (R2) so the apps can open it.

Only mail from the addresses in RECALL_MAIL_FROM is taken, and only when the receiving server
found it authentic: the `From` line of a mail is otherwise anyone's to write. The receiving
server (Cloudflare Email Routing) puts its verdict in an Authentication-Results header above
everything the sender wrote, so only the first such header is read, and only when it names that
server (RECALL_MAIL_RECEIVER, default mx.cloudflare.net) and says dmarc=pass. A receiver that
checks this itself and hands over only authentic mail (AgentMail, which leaves the rest out of
what it lists) is taken at its word. Anything else is refused with a reason: a bounce to the
sender where the receiver can send one, a label on the message in the inbox otherwise. A text that looks like it
holds a secret is refused as a memory or a note would be.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses

from . import ingest, sync
from .config import Settings

TAG = "email"
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 10_000_000
SMALL_INLINE = 30_000       # an inline picture under this is a logo in a signature, not something sent
MAX_TITLE = 140
VERIFYING = frozenset({"agentmail"})    # receivers that hand over only mail they found authentic
TEXT_TYPES = ("text/plain", "text/markdown", "text/csv", "application/json")
TEXT_ENDINGS = (".txt", ".md", ".csv", ".json", ".log")

_ONE_LINK = re.compile(r"\s*<?(https?://[^\s<>]+)>?\s*")
_FORWARD = re.compile(r"^\s*(?:(?:fwd?|aw|re)\s*:\s*)+", re.IGNORECASE)
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class Refused(Exception):
    """The mail is not saved; the words go back to its sender."""


@dataclass
class Original:
    """A file to keep as it arrived: where (the key), and the bytes."""
    key: str
    filename: str
    content_type: str
    data: bytes


@dataclass
class Result:
    saved: list[dict] = field(default_factory=list)         # {"id", "title", "chunks"}
    originals: list[Original] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)        # what was left out, and why


def senders(env=os.environ) -> frozenset[str]:
    return frozenset(a.strip().lower() for a in env.get("RECALL_MAIL_FROM", "").split(",") if a.strip())


def authentic(msg: EmailMessage, receiver: str | None = None) -> bool:
    """Did the receiving server find that the mail really comes from its From address?"""
    receiver = receiver or os.environ.get("RECALL_MAIL_RECEIVER", "").strip() or "mx.cloudflare.net"
    verdicts = msg.get_all("authentication-results") or []
    if not verdicts:
        return False
    server, _, results = " ".join(str(verdicts[0]).split()).partition(";")     # the first is the receiver's own
    return server.split()[:1] == [receiver] and any(
        part.strip().split(" ")[0].lower() == "dmarc=pass" for part in results.split(";"))


def _from(msg: EmailMessage) -> str:
    found = [addr for _, addr in getaddresses(msg.get_all("from", [])) if addr]
    return found[0].lower() if len(found) == 1 else ""      # two senders is not a mail a person wrote


def _title(msg: EmailMessage, text: str) -> str:
    subject = _FORWARD.sub("", " ".join(str(msg.get("subject", "")).split()))
    if subject:
        return subject[:MAX_TITLE]
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first[:72] or "a mail without a subject"


def _body(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, ValueError):                       # a charset Python does not know
        content = (part.get_payload(decode=True) or b"").decode(errors="replace")
    if part.get_content_type() == "text/html":
        import trafilatura

        content = trafilatura.extract(content, include_comments=False, include_tables=True) or re.sub(r"<[^>]+>", " ", content)
    return content.replace("\r\n", "\n").strip()


def _file_text(name: str, kind: str, data: bytes) -> str:
    """What a file says, when it is a kind that can be read."""
    if kind == "application/pdf" or data.startswith(b"%PDF-"):
        from pypdf import PdfReader

        try:
            return "\n\n".join((page.extract_text() or "") for page in PdfReader(io.BytesIO(data)).pages).strip()
        except Exception:                                   # a damaged or locked PDF is still worth keeping
            return ""
    if kind in TEXT_TYPES or name.lower().endswith(TEXT_ENDINGS):
        return data.decode(errors="replace").strip()
    return ""


def _attachments(msg: EmailMessage) -> list[tuple[str, str, bytes]]:
    out = []
    for n, part in enumerate(msg.iter_attachments(), 1):
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes) or not data:
            continue
        kind = part.get_content_type()
        if part.get_content_disposition() == "inline" and kind.startswith("image/") and len(data) < SMALL_INLINE:
            continue
        name = (part.get_filename() or f"attachment-{n}").replace("\\", "/").rsplit("/", 1)[-1].strip() or f"attachment-{n}"
        out.append((name[:120], kind, data))
    return out


def accept(
    settings: Settings, raw: bytes, allowed: frozenset[str] | None = None,
    save_text=ingest.ingest_text, save_page=ingest.ingest, store=ingest.store, verified: bool = False,
    keep_files: bool = True,
) -> Result:
    """Save one mail. Raises Refused with the reason when nothing of it is to be kept.
    `verified`: whoever received the mail already found it authentic, so no header is asked.
    `keep_files`: the caller has somewhere to keep the files; without it an attachment is saved
    by what it says and no original is promised."""
    allowed = senders() if allowed is None else allowed
    if not allowed:
        raise Refused("saving by mail is not set up here")
    msg = message_from_bytes(raw, policy=policy.default)
    sender = _from(msg)
    if not (verified or authentic(msg)) or sender not in allowed:
        raise Refused("this address only saves mail from its owner")

    text = _body(msg)
    title = _title(msg, text)
    files = _attachments(msg)
    result = Result()

    link = _ONE_LINK.fullmatch(text)
    if link:
        try:
            source, chunks = save_page(settings, link.group(1), None, [TAG])
        except SystemExit as exc:                           # nothing readable there
            raise Refused(f"could not save that page: {exc}") from None
        except Exception as exc:                            # the site did not answer
            raise Refused(f"could not read that page ({type(exc).__name__})") from None
        result.saved.append({"id": source, "title": link.group(1), "chunks": chunks})
    elif text:
        names = ", ".join(name for name, _, _ in files[:MAX_ATTACHMENTS])
        try:
            source, chunks = save_text(settings, text + (f"\n\nAttached: {names}" if names else ""), title, [TAG])
        except ValueError as exc:                           # it looks like it holds a secret
            raise Refused(str(exc)) from None
        except SystemExit as exc:
            raise Refused(str(exc)) from None
        result.saved.append({"id": source, "title": title, "chunks": chunks})

    for name, kind, data in files[:MAX_ATTACHMENTS]:
        if len(data) > MAX_ATTACHMENT_BYTES:
            result.skipped.append(f"{name}: larger than {MAX_ATTACHMENT_BYTES // 1_000_000} MB")
            continue
        said = _file_text(name, kind, data)
        if found := sync.find_secret(said):
            result.skipped.append(f"{name}: looks like it holds a secret ({found})")
            continue
        digest = hashlib.sha256(data).hexdigest()[:16]
        key = f"mail/{digest}/{_UNSAFE.sub('-', name).strip('-.') or 'file'}"
        about = f'{name}: a file mailed to recall with "{title}".'
        source, chunks = store(
            settings, f"mail:{digest}", name, f"{about}\n\n{said}" if said else about, [TAG, "attachment"],
            {"original": {"key": key, "filename": name, "content_type": kind, "size": len(data)}} if keep_files else None,
        )
        result.saved.append({"id": source, "title": name, "chunks": chunks})
        if keep_files:
            result.originals.append(Original(key, name, kind, data))
    for name, _, _ in files[MAX_ATTACHMENTS:]:
        result.skipped.append(f"{name}: only the first {MAX_ATTACHMENTS} files of a mail are kept")

    if not result.saved:
        raise Refused("there was nothing in this mail to save")
    return result
