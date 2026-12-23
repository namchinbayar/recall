"""Sites whose pages do not hold what is worth saving: posts on X and videos on YouTube.

X shows a signed-out reader a "JavaScript is not available" notice. Its embed service gives a
post's text for free, but cuts a long one short; that one is asked for once more through Bright
Data's X scraper. YouTube's page holds a video's description, not what is said in it: yt-dlp
reads the captions, and Bright Data's YouTube scraper is asked when YouTube refuses yt-dlp (it
often does that to a server). Bright Data is used only when BRIGHTDATA_API_KEY is set, and only
the link's address is sent there; it is billed per record."""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit

import httpx

X_EMBED = "https://publish.twitter.com/oembed"
SCRAPER_API = "https://api.brightdata.com/datasets/v3"
X_POSTS = "gd_lwxkxvnf1cynvib9co"           # Bright Data's scraper for posts on X
YOUTUBE_VIDEOS = "gd_lk56epmy2i5g7lzu0k"    # and for videos on YouTube
SCRAPER_WAIT = 90                           # seconds; a record usually takes 10 to 60
PARAGRAPH_SECONDS = 45                      # of speech in one paragraph of a transcript


def load(url: str) -> tuple[str, str] | None:
    """(title, text) of a post or a video. None for any other link, and for a video that could
    not be read this way, which is then read as a page. A post on X never is: the page is only
    a notice, so one that cannot be read is an error."""
    if post := x_post(url):
        return read_x(post)
    if video := youtube_id(url):
        return read_youtube(video)
    return None


def scraped(dataset: str, url: str) -> dict | None:
    """One record from a Bright Data scraper; None when that is not set up or did not work."""
    key = os.environ.get("BRIGHTDATA_API_KEY", "").strip()
    if not key:
        return None
    headers, until = {"Authorization": f"Bearer {key}"}, time.monotonic() + SCRAPER_WAIT
    try:
        # Answers with the record, or after a minute with the number of a job still running.
        resp = httpx.post(f"{SCRAPER_API}/scrape", params={"dataset_id": dataset, "format": "json"},
                          headers=headers, json=[{"url": url}], timeout=75)
        job = resp.json().get("snapshot_id") if resp.status_code == 202 else None
        while resp.status_code == 202 and job and time.monotonic() < until:
            time.sleep(5)
            resp = httpx.get(f"{SCRAPER_API}/snapshot/{job}", params={"format": "json"}, headers=headers, timeout=20)
        reply = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        print(f"Bright Data could not read {url} ({type(exc).__name__})", file=sys.stderr)
        return None
    record = reply[0] if isinstance(reply, list) and reply else reply
    if not isinstance(record, dict) or record.get("error"):
        print(f"Bright Data could not read {url} (HTTP {resp.status_code})", file=sys.stderr)
        return None
    return record


# ----- X ---------------------------------------------------------------------

def x_post(url: str) -> str | None:
    """The plain address of the post a link points at, or None."""
    parts = urlsplit(url)
    if not re.fullmatch(r"(www\.|mobile\.)?(x|twitter)\.com", (parts.hostname or "").lower()):
        return None
    m = re.match(r"/(?:i/web|i|(\w+))/status(?:es)?/(\d+)(?:/|$)", parts.path)
    return f"https://x.com/{m.group(1) or 'i'}/status/{m.group(2)}" if m else None


def _plain(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", fragment))).strip()


def read_x(post: str) -> tuple[str, str]:
    author, text, date = "", "", ""
    try:
        resp = httpx.get(X_EMBED, params={"url": post, "omit_script": "1", "dnt": "1", "hide_thread": "1"},
                         timeout=20, follow_redirects=True)
        if resp.status_code == 200:
            reply = resp.json()
            author, quote = reply.get("author_name") or "", reply.get("html") or ""
            body = re.search(r"<p[^>]*>(.*?)</p>", quote, re.S)
            text = _plain(body.group(1)) if body else ""
            dates = re.findall(r"<a [^>]*>([^<]*)</a>\s*</blockquote>", quote)
            date = _plain(dates[-1]) if dates else ""
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        print(f"X's embed service did not answer for {post} ({type(exc).__name__})", file=sys.stderr)

    link = r"(?:https?://|pic\.(?:twitter|x)\.com/)\S+"
    words = re.sub(link, "", text).strip()
    cut = words.endswith("…")
    if cut or not words:
        record = scraped(X_POSTS, post) or {}
        whole = str(record.get("description") or "").strip()
        if len(whole) > len(words):
            text, words, cut = whole, whole, False
            author = author or record.get("name") or ""
            date = date or str(record.get("date_posted") or "")[:10]
    if not words:
        raise SystemExit(f"could not read any text in the post at {post}: it may be deleted, private, "
                         "an article, or only a picture or a link")
    if cut:
        text += "\n\n(X gave only the beginning of this post.)"
    first = " ".join(words.split())
    title = f"{author or 'A post'} on X: {first[:80].rstrip()}{'…' if len(first) > 80 else ''}"
    return title, f"{author or 'Someone'} on X{', ' + date if date else ''}:\n\n{text}"


# ----- YouTube ---------------------------------------------------------------

def youtube_id(url: str) -> str | None:
    parts = urlsplit(url)
    host = re.sub(r"^(www|m|music)\.", "", (parts.hostname or "").lower())
    found = None
    if host == "youtu.be":
        found = parts.path.strip("/").split("/")[0]
    elif host == "youtube.com":
        m = re.match(r"/(?:shorts|live|embed)/([^/]+)", parts.path)
        found = m.group(1) if m else parse_qs(parts.query).get("v", [""])[0] if parts.path == "/watch" else None
    return found if found and re.fullmatch(r"[\w-]{11}", found) else None


def _track(info: dict) -> str | None:
    """The address of the best captions: written by a person before made by a machine, in the
    video's own language, then English, then any. Never a machine translation."""
    spoken = (info.get("language") or "").split("-")[0]

    def pick(tracks: dict, langs: list[str]) -> str | None:
        for lang in langs:
            for fmt in tracks.get(lang) or []:
                if fmt.get("ext") == "json3" and fmt.get("url"):
                    return fmt["url"]
        return None

    def order(tracks: dict) -> list[str]:
        names = [n for n in tracks if n != "live_chat"]
        rank = {spoken: 0, "en": 1} if spoken else {"en": 1}
        return sorted(names, key=lambda n: rank.get(n.split("-")[0], 2))

    written, machine = info.get("subtitles") or {}, info.get("automatic_captions") or {}
    # Machine captions are listed with their translations into every language; "-orig" marks the real one.
    own = [n for n in machine if n.endswith("-orig")] or [n for n in order(machine) if n.split("-")[0] == (spoken or "en")]
    return pick(written, order(written)) or pick(machine, own)


def _transcript(captions: dict) -> str:
    """The words of YouTube's json3 captions, in paragraphs of about PARAGRAPH_SECONDS."""
    paragraphs, words, began = [], [], None
    for event in captions.get("events") or []:
        said = "".join(seg.get("utf8") or "" for seg in event.get("segs") or []).strip()
        if not said:
            continue
        at = (event.get("tStartMs") or 0) / 1000
        if began is not None and at - began >= PARAGRAPH_SECONDS:
            paragraphs.append(" ".join(words))
            words, began = [], None
        began = at if began is None else began
        words.append(" ".join(said.split()))
    return "\n\n".join(p for p in [*paragraphs, " ".join(words)] if p)


def captions(video: str) -> tuple[dict, str] | None:
    """(what yt-dlp knows about a video, its transcript or ""); None when YouTube refused."""
    import yt_dlp   # slow to import, and only needed here

    class Quiet:
        def debug(self, message): pass
        info = warning = error = debug

    options = {
        "quiet": True, "no_warnings": True, "logger": Quiet(), "skip_download": True, "noplaylist": True,
        "socket_timeout": 15, "cachedir": False,
        "ignore_no_formats_error": True,    # the video itself is not wanted, so not finding it is no failure
        "extractor_args": {"youtube": {"skip": ["hls", "dash", "translated_subs"]}},
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video}", download=False)
            if not info or not info.get("title"):
                return None
            track = _track(info)
            return info, _transcript(json.loads(ydl.urlopen(track).read())) if track else ""
    except Exception as exc:    # yt-dlp raises many kinds of error, and none is a reason to fail the save
        print(f"yt-dlp could not read the video {video} ({type(exc).__name__}: {str(exc)[:200]})", file=sys.stderr)
        return None


def read_youtube(video: str) -> tuple[str, str] | None:
    url = f"https://www.youtube.com/watch?v={video}"
    if found := captions(video):
        info, spoken = found
        title, channel = info["title"], info.get("channel") or info.get("uploader") or ""
        about, day = info.get("description") or "", info.get("upload_date") or ""
        day = f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 else ""
    elif record := scraped(YOUTUBE_VIDEOS, url):
        title, channel = record.get("title") or "", str(record.get("youtuber") or "").lstrip("@")
        about, day = record.get("description") or "", str(record.get("date_posted") or "")[:10]
        spoken = record.get("transcript") if isinstance(record.get("transcript"), str) else ""
        # One long line: broken at sentence ends, so chunks do not split mid-word.
        spoken = re.sub(r"(.{600,}?[.?!]) ", r"\1\n\n", spoken)
    else:
        return None
    if not title or not (about.strip() or spoken):
        return None
    head = f"{title}\nYouTube video{' by ' + channel if channel else ''}{', ' + day if day else ''}"
    parts = [head, about.strip(), f"Transcript:\n\n{spoken}" if spoken else "(This video has no captions, so there is no transcript.)"]
    return title, "\n\n".join(p for p in parts if p)
