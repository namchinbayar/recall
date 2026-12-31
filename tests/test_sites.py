import json

import pytest

from recall import sites, sources

POST = "https://x.com/someone/status/123"


def embed(monkeypatch, body, status=200):
    reply = {"author_name": "Some One", "html":
             f'<blockquote class="twitter-tweet"><p lang="en" dir="ltr">{body}</p>&mdash; Some One (@someone) '
             '<a href="https://x.com/someone/status/123?ref_src=x">November 27, 2026</a></blockquote>'}
    monkeypatch.setattr(sites.httpx, "get", lambda url, **kw: sites.httpx.Response(status, json=reply if status == 200 else {}))


@pytest.fixture
def scraper(monkeypatch):
    """What Bright Data returns ("record"), and what it was asked for ("asked")."""
    state = {"record": None, "asked": []}
    monkeypatch.setattr(sites, "scraped", lambda dataset, url: state["asked"].append((dataset, url)) or state["record"])
    return state


def test_which_links_are_posts_and_videos():
    for link in ("https://twitter.com/someone/status/123?s=20", "https://mobile.twitter.com/someone/status/123/photo/1", POST):
        assert sites.x_post(link) == POST
    assert sites.x_post("https://x.com/i/web/status/123") == "https://x.com/i/status/123"
    for link in ("https://x.com/someone", "https://notx.com/someone/status/123", "https://x.com/someone/status/12a"):
        assert sites.x_post(link) is None
    video = "UF8uR6Z6KLc"
    for link in (f"https://www.youtube.com/watch?v={video}&t=30s", f"https://youtu.be/{video}?si=a", f"https://m.youtube.com/shorts/{video}",
                 f"https://www.youtube.com/live/{video}", f"https://music.youtube.com/watch?list=a&v={video}"):
        assert sites.youtube_id(link) == video
    for link in ("https://www.youtube.com/@stanford", "https://www.youtube.com/playlist?list=PL1", "https://x.test/watch?v=" + video):
        assert sites.youtube_id(link) is None
    assert sites.load("https://x.test/page") is None


def test_a_post_is_read_from_the_embed_service(monkeypatch, scraper):
    embed(monkeypatch, 'Ships &amp; sails<br><br>See <a href="https://t.co/a">https://t.co/a</a>')
    link = "https://twitter.com/someone/status/123?s=20"
    source, title, text = sources.load(link)
    assert source == link and title == "Some One on X: Ships & sails See"
    assert text == "Some One on X, November 27, 2026:\n\nShips & sails\n\nSee https://t.co/a"
    assert sources.load(link, "Mine")[1] == "Mine"
    assert scraper["asked"] == []                                                 # the free answer was whole


def test_a_post_cut_short_is_asked_for_whole(monkeypatch, scraper):
    embed(monkeypatch, 'The beginning of a long… <a href="https://t.co/a">pic.twitter.com/a</a>')
    scraper["record"] = {"description": "The beginning of a long post, and its end.", "name": "Some One"}
    assert sites.load(POST)[1].endswith("The beginning of a long post, and its end.")
    assert scraper["asked"] == [(sites.X_POSTS, POST)]
    scraper["record"] = None                                                      # what there is, and saying so
    text = sites.load(POST)[1]
    assert "The beginning of a long…" in text and "only the beginning" in text


def test_a_post_with_nothing_to_read_is_an_error_not_a_page(monkeypatch, scraper):
    monkeypatch.setattr(sources, "_load_url", lambda *a: pytest.fail("X's page is only a notice"))
    embed(monkeypatch, '<a href="https://t.co/a">https://t.co/a</a>')
    with pytest.raises(SystemExit, match="could not read any text"):
        sources.load(POST)
    embed(monkeypatch, "", status=404)
    with pytest.raises(SystemExit, match="could not read any text"):
        sources.load(POST)
    scraper["record"] = {"description": "Read after all.", "name": "Some One", "date_posted": "2026-11-27T10:00:00Z"}
    assert sources.load(POST)[2] == "Some One on X, 2026-11-27:\n\nRead after all."


INFO = {"title": "A talk", "channel": "Stanford", "upload_date": "20080308", "description": "About the talk."}


def test_a_video_is_read_with_its_transcript(monkeypatch, scraper):
    monkeypatch.setattr(sites, "captions", lambda video: (INFO, "Thank you. I am honored."))
    link = "https://youtu.be/UF8uR6Z6KLc"
    assert sources.load(link) == (link, "A talk", "A talk\nYouTube video by Stanford, 2008-03-08\n\nAbout the talk.\n\n"
                                  "Transcript:\n\nThank you. I am honored.")
    monkeypatch.setattr(sites, "captions", lambda video: (INFO, ""))
    assert "no captions" in sources.load(link)[2]
    assert scraper["asked"] == []                                                 # YouTube answered


def test_a_video_youtube_refuses_is_asked_for_through_the_scraper_then_read_as_a_page(monkeypatch, scraper):
    monkeypatch.setattr(sites, "captions", lambda video: None)
    scraper["record"] = {"title": "A talk", "youtuber": "@stanford", "description": "About.", "date_posted": "2008-03-08T00:00:00Z",
                         "transcript": "One more sentence is said here. " * 60}
    title, text = sites.load("https://youtu.be/UF8uR6Z6KLc")
    assert title == "A talk" and "by stanford, 2008-03-08" in text
    assert max(len(p) for p in text.split("\n\n")) < 700
    assert scraper["asked"] == [(sites.YOUTUBE_VIDEOS, "https://www.youtube.com/watch?v=UF8uR6Z6KLc")]
    scraper["record"] = None
    monkeypatch.setattr(sources, "_load_url", lambda url, title: (url, "page", "read as a page"))
    assert sources.load("https://youtu.be/UF8uR6Z6KLc")[2] == "read as a page"


def track(name):
    return [{"ext": "vtt", "url": name + ".vtt"}, {"ext": "json3", "url": name}]


def test_captions_by_a_person_in_the_spoken_language_come_first():
    both = {"language": "de", "subtitles": {"live_chat": track("chat"), "en": track("en"), "de-DE": track("de")},
            "automatic_captions": {"de-orig": track("auto")}}
    assert sites._track(both) == "de"
    machine = {"language": "mn", "automatic_captions": {"en": track("translated"), "mn-orig": track("own")}}
    assert sites._track(machine) == "own"
    assert sites._track({"language": "mn", "automatic_captions": {"fr": track("translated")}}) is None
    assert sites._track({}) is None


def test_a_transcript_is_broken_into_paragraphs_by_time():
    said = lambda at, *words: {"tStartMs": at * 1000, "segs": [{"utf8": w} for w in words]}
    events = [{"tStartMs": 0}, said(1, "Thank", " you."), said(2, "\n"), said(30, "I am\nhonored."), said(50, "Today.")]
    assert sites._transcript({"events": events}) == "Thank you. I am honored.\n\nToday."
    assert sites._transcript({}) == ""


def test_yt_dlp_failing_is_quiet(monkeypatch):
    import yt_dlp

    class Refused(yt_dlp.YoutubeDL):
        def extract_info(self, *a, **kw):
            raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", Refused)
    assert sites.captions("UF8uR6Z6KLc") is None


def test_the_scraper_is_asked_only_when_set_up_and_waits_for_a_slow_job(monkeypatch):
    replies, calls = [], []

    def answer(request):
        calls.append((request.method, request.url.path, request.headers["authorization"]))
        status, body = replies.pop(0)
        return sites.httpx.Response(status, text=body if isinstance(body, str) else json.dumps(body))

    client = sites.httpx.Client(transport=sites.httpx.MockTransport(answer))
    monkeypatch.setattr(sites.httpx, "post", client.post)
    monkeypatch.setattr(sites.httpx, "get", client.get)
    monkeypatch.setattr(sites.time, "sleep", lambda s: None)
    monkeypatch.delenv("BRIGHTDATA_API_KEY", raising=False)
    assert sites.scraped("ds", POST) is None and calls == []
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "key")
    replies[:] = [(202, {"snapshot_id": "sd_1"}), (202, {"status": "running"}), (200, [{"description": "x"}])]
    assert sites.scraped("ds", POST) == {"description": "x"}
    assert calls[0] == ("POST", "/datasets/v3/scrape", "Bearer key") and calls[2][1] == "/datasets/v3/snapshot/sd_1"
    for reply in ((400, "Customer is not active"), (200, [{"error": "dead page"}]), (200, []), (200, "not json")):
        replies[:] = [reply]
        assert sites.scraped("ds", POST) is None
