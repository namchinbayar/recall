"""Turn a path, URL, or raw string into (source_id, title, text).

A page whose text is drawn by its scripts reads as almost nothing when fetched plainly. When
CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_BROWSER_TOKEN are set, such a page is loaded once more in a
real browser (Cloudflare Browser Run, its /markdown quick action) and that text is kept. Only
the page's address is sent there. Unset, or when the browser fails, the plain read stands.

A page that still reads as almost nothing, or that refused the plain fetch as a bot, is asked for
one last time through Bright Data's Web Unlocker when BRIGHTDATA_API_KEY is set (its zone is
BRIGHTDATA_ZONE, "web_unlocker" unless set). Only the page's address is sent there too.
BRIGHTDATA_API replaces the API's address, for a network whose DNS filter blocks the usual one.

A post on X or a video on YouTube is read by sites.py instead."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
import trafilatura
from pypdf import PdfReader

from . import sites


MAX_FETCH_BYTES = 30_000_000   # of one page or PDF; more than that is not something to read whole
RENDER_BELOW = 400             # characters: a page that reads as less than this was probably drawn by its scripts
RENDER_API = "https://api.cloudflare.com/client/v4/accounts/{account}/browser-run/markdown"
UNLOCK_API = "https://ub.api.brightdata.com/request"
REFUSED = {403, 406, 429, 503}  # statuses a site gives a visitor it takes for a bot; a 404 or a sign-in is not one


def _is_url(s: str) -> bool:
    return s.startswith(("http://", "https://"))


def _fetch(url: str) -> tuple[bytes, str, str]:
    """(body, content type, text encoding) of a URL. Stops reading at MAX_FETCH_BYTES."""
    data = bytearray()
    with httpx.stream("GET", url, follow_redirects=True, timeout=30, headers={
        "User-Agent": "recall/0.1 (personal knowledge base)"
    }) as resp:
        resp.raise_for_status()
        for part in resp.iter_bytes():
            data += part
            if len(data) > MAX_FETCH_BYTES:
                raise SystemExit(f"{url} is larger than {MAX_FETCH_BYTES // 1_000_000} MB; download it and add the part you need")
        return bytes(data), resp.headers.get("content-type", ""), resp.encoding or "utf-8"


def _is_pdf(data: bytes, content_type: str) -> bool:
    return "application/pdf" in content_type.lower() or data.startswith(b"%PDF-")


def rendered(url: str) -> str:
    """The page as Markdown after a browser loaded it and its scripts ran; "" when that is not
    set up or did not work, which is never a reason to fail the save."""
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_BROWSER_TOKEN", "").strip()
    if not (account and token):
        return ""
    try:
        resp = httpx.post(RENDER_API.format(account=account), timeout=60,
                          headers={"Authorization": f"Bearer {token}"},
                          json={"url": url, "gotoOptions": {"waitUntil": "networkidle0"}})
        reply = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        print(f"the browser could not load {url} ({type(exc).__name__}); keeping the plain read", file=sys.stderr)
        return ""
    if resp.status_code != 200 or not reply.get("success") or not isinstance(reply.get("result"), str):
        print(f"the browser could not load {url} (HTTP {resp.status_code}); keeping the plain read", file=sys.stderr)
        return ""
    return reply["result"]


def unlocked(url: str) -> tuple[bytes, str, str] | None:
    """What the page returned through Bright Data's Web Unlocker, in _fetch's shape; None when
    that is not set up or did not work, which is never a reason to fail the save."""
    key = os.environ.get("BRIGHTDATA_API_KEY", "").strip()
    if not key:
        return None
    zone = os.environ.get("BRIGHTDATA_ZONE", "").strip() or "web_unlocker"
    api = os.environ.get("BRIGHTDATA_API", "").strip() or UNLOCK_API
    data = bytearray()
    try:
        with httpx.stream("POST", api, timeout=60, headers={"Authorization": f"Bearer {key}"},
                          json={"zone": zone, "url": url, "format": "raw"}) as resp:
            # The API answers 200 even when the page did not load: the page's own status, and
            # the reason for a refusal, are in headers.
            status = resp.headers.get("x-brd-status-code") or str(resp.status_code)
            problem = resp.headers.get("x-brd-err-code") or resp.headers.get("x-brd-error-code")
            if resp.status_code != 200 or problem or not status.startswith("2"):
                print(f"Web Unlocker could not load {url} ({problem or 'HTTP ' + status})", file=sys.stderr)
                return None
            for part in resp.iter_bytes():
                data += part
                if len(data) > MAX_FETCH_BYTES:
                    print(f"Web Unlocker returned too much for {url}", file=sys.stderr)
                    return None
            return bytes(data), resp.headers.get("content-type", ""), resp.encoding or "utf-8"
    except httpx.HTTPError as exc:
        print(f"Web Unlocker could not load {url} ({type(exc).__name__})", file=sys.stderr)
        return None


def _pdf_text(reader: PdfReader) -> str:
    return "\n\n".join((page.extract_text() or "") for page in reader.pages)


def from_response(url: str, data: bytes, content_type: str, encoding: str, title: str | None = None) -> tuple[str, str, str]:
    """(source, title, text) for what a URL returned: a PDF is read as a PDF, anything else as a page."""
    if _is_pdf(data, content_type):
        try:
            reader = PdfReader(io.BytesIO(data))
            text = _pdf_text(reader)
            named = (reader.metadata.title or "").strip() if reader.metadata else ""
        except Exception as exc:    # pypdf raises many kinds of error for a damaged or locked file
            raise SystemExit(f"could not read the PDF at {url}: {type(exc).__name__}") from None
        return url, title or named or unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or url, text
    html = data.decode(encoding, errors="replace")
    extracted = trafilatura.extract(html, include_comments=False, include_tables=True, url=url)
    meta = trafilatura.extract_metadata(html, default_url=url)
    page_title = (meta.title if meta and meta.title else None) or url
    return url, title or page_title, extracted or ""


def _front_title(drawn: str) -> str:
    """The title in the front matter that starts a rendered page; "" when it has none."""
    front = re.match(r"---\n(.*?)^---[ \t]*$", drawn, re.S | re.M)
    line = re.search(r"^title:[ \t]*(.*?)[ \t]*$", front.group(1), re.M) if front else None
    named = line.group(1) if line else ""
    if len(named) > 1 and named[0] == named[-1] == '"':
        try:
            return json.loads(named).strip()        # a quoted value escapes as JSON does
        except ValueError:
            return named[1:-1].strip()
    return named


def _load_url(url: str, title: str | None) -> tuple[str, str, str]:
    """A plain fetch, then a browser, then Web Unlocker, stopping at the first that reads as a page."""
    refused = None
    try:
        data, content_type, encoding = _fetch(url)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in REFUSED:
            raise
        refused, source, found_title, text = exc, url, title or url, ""
    else:
        source, found_title, text = from_response(url, data, content_type, encoding, title)
        if _is_pdf(data, content_type):
            return source, found_title, text

    if refused is None and len(text.strip()) < RENDER_BELOW:
        drawn = rendered(url)
        if len(drawn.strip()) > len(text.strip()):
            text = drawn
            # The plain read's title can be that of a notice ("Please update your browser").
            named = _front_title(drawn)
            if named and not title:
                found_title = named
    if len(text.strip()) < RENDER_BELOW:
        reply = unlocked(url)
        if reply:
            _, better_title, better = from_response(url, *reply, title)
            if len(better.strip()) > len(text.strip()):
                return url, better_title if refused or found_title == url else found_title, better
    if refused and not text.strip():
        raise refused
    return source, found_title, text


def load(target: str, title: str | None = None) -> tuple[str, str, str]:
    """Return (source, title, text).

    target may be a URL, a file path, or '-' for stdin.
    source is the stable identifier used for dedupe and re-ingest.
    """
    if target == "-":
        text = sys.stdin.read()
        digest = hashlib.sha256(text.encode()).hexdigest()[:12]
        return f"stdin:{digest}", title or f"stdin {digest}", text

    if _is_url(target):
        if found := sites.load(target):
            return target, title or found[0], found[1]
        return _load_url(target, title)

    path = Path(target).expanduser()
    if not path.is_file():
        raise SystemExit(f"not a file or URL: {target}")

    if path.suffix.lower() == ".pdf":
        text = _pdf_text(PdfReader(str(path)))
    else:
        text = path.read_text(errors="replace")

    return f"file:{path.resolve()}", title or path.name, text
