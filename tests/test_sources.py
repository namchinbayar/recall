import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from recall import sources


def pdf(text: str, title: str | None = None) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(300, 200)
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode())
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Contents")] = writer._add_object(content)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    if title:
        writer.add_metadata({"/Title": title})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_a_pdf_url_is_read_as_a_pdf():
    source, title, text = sources.from_response(
        "https://x.test/papers/attention.pdf", pdf("hello from a pdf", "A paper"), "application/pdf", "utf-8")
    assert source == "https://x.test/papers/attention.pdf"
    assert title == "A paper"
    assert "hello from a pdf" in text


def test_a_pdf_is_recognized_by_its_first_bytes_and_named_after_its_file():
    # Some servers send PDFs as application/octet-stream.
    _, title, text = sources.from_response(
        "https://x.test/files/my%20notes.pdf?download=1", pdf("plain words"), "application/octet-stream", "utf-8")
    assert title == "my notes.pdf"
    assert "plain words" in text
    assert sources.from_response("https://x.test/a.pdf", pdf("x"), "", "utf-8", title="Mine")[1] == "Mine"


def test_a_damaged_pdf_says_so():
    with pytest.raises(SystemExit, match="could not read the PDF"):
        sources.from_response("https://x.test/a.pdf", b"%PDF-1.7 not really", "application/pdf", "utf-8")


def test_a_page_is_still_read_as_a_page():
    html = ("<html><head><title>Reloading niri</title></head><body><article><h1>Reloading niri</h1>"
            + "<p>The compositor reloads its config when the file changes on disk.</p>" * 5 + "</article></body></html>")
    source, title, text = sources.from_response("https://x.test/niri", html.encode(), "text/html; charset=utf-8", "utf-8")
    assert (source, title) == ("https://x.test/niri", "Reloading niri")
    assert "reloads its config" in text


def test_load_fetches_a_url(monkeypatch):
    monkeypatch.setattr(sources, "_fetch", lambda url: (pdf("fetched words"), "application/pdf", "utf-8"))
    assert "fetched words" in sources.load("https://x.test/a.pdf")[2]


def test_a_page_drawn_by_its_scripts_is_read_in_a_browser(monkeypatch):
    shell = b"<html><head><title>Pricing</title></head><body><div id='root'></div><script src='app.js'></script></body></html>"
    monkeypatch.setattr(sources, "_fetch", lambda url: (shell, "text/html", "utf-8"))
    asked = []
    monkeypatch.setattr(sources, "rendered", lambda url: asked.append(url) or "# Pricing\n\nThe team plan is $20 a seat.")
    assert sources.load("https://x.test/pricing") == ("https://x.test/pricing", "Pricing", "# Pricing\n\nThe team plan is $20 a seat.")
    monkeypatch.setattr(sources, "rendered", lambda url: "")                      # not set up, or it failed: the plain read stands
    assert sources.load("https://x.test/pricing")[2] == ""
    monkeypatch.setattr(sources, "_fetch", lambda url: (pdf("a short pdf"), "application/pdf", "utf-8"))
    sources.load("https://x.test/a.pdf")
    assert asked == ["https://x.test/pricing"]                                    # a PDF is never sent to the browser


def test_the_browser_is_asked_only_when_it_is_set_up_and_its_failures_are_quiet(monkeypatch):
    calls = []

    class Reply:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    def post(url, **kw):
        calls.append((url, kw["headers"]["Authorization"], kw["json"]["url"]))
        return Reply({"success": True, "result": "# Drawn"})

    monkeypatch.setattr(sources.httpx, "post", post)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    assert sources.rendered("https://x.test/p") == "" and calls == []
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("CLOUDFLARE_BROWSER_TOKEN", "tok")
    assert sources.rendered("https://x.test/p") == "# Drawn"
    assert calls == [("https://api.cloudflare.com/client/v4/accounts/acct/browser-run/markdown", "Bearer tok", "https://x.test/p")]
    monkeypatch.setattr(sources.httpx, "post", lambda url, **kw: Reply({"success": False, "errors": [{"message": "no"}]}))
    assert sources.rendered("https://x.test/p") == ""


ARTICLE = ("<html><head><title>Plans</title></head><body><article><h1>Plans</h1>"
           + "".join(f"<p>Plan {n} costs twenty dollars for each seat every month, with {n * 10} projects.</p>" for n in range(1, 13)) + "</article></body></html>").encode()


def refuse(status):
    def fetch(url):
        request = sources.httpx.Request("GET", url)
        raise sources.httpx.HTTPStatusError("no", request=request, response=sources.httpx.Response(status, request=request))
    return fetch


def test_a_page_that_refuses_the_fetch_is_asked_for_through_the_unlocker(monkeypatch):
    asked = []
    monkeypatch.setattr(sources, "rendered", lambda url: "")
    monkeypatch.setattr(sources, "unlocked", lambda url: asked.append(url) or (ARTICLE, "text/html", "utf-8"))
    monkeypatch.setattr(sources, "_fetch", refuse(403))
    source, title, text = sources.load("https://x.test/plans")
    assert (source, title) == ("https://x.test/plans", "Plans") and "twenty dollars" in text
    monkeypatch.setattr(sources, "_fetch", refuse(404))                           # gone is gone: not worth a request
    with pytest.raises(sources.httpx.HTTPStatusError):
        sources.load("https://x.test/gone")
    monkeypatch.setattr(sources, "_fetch", lambda url: (ARTICLE, "text/html", "utf-8"))
    sources.load("https://x.test/fine")                                           # it read as a page already
    assert asked == ["https://x.test/plans"]
    monkeypatch.setattr(sources, "_fetch", refuse(403))
    monkeypatch.setattr(sources, "unlocked", lambda url: None)                    # the first error is the one reported
    with pytest.raises(sources.httpx.HTTPStatusError):
        sources.load("https://x.test/plans")


def test_the_unlocker_comes_after_the_browser(monkeypatch):
    asked = []
    monkeypatch.setattr(sources, "_fetch", lambda url: (b"<html><body></body></html>", "text/html", "utf-8"))
    monkeypatch.setattr(sources, "unlocked", lambda url: asked.append(url) or (ARTICLE, "text/html", "utf-8"))
    monkeypatch.setattr(sources, "rendered", lambda url: "drawn words " * 50)
    assert sources.load("https://x.test/a")[2].startswith("drawn words") and asked == []
    monkeypatch.setattr(sources, "rendered", lambda url: "")
    assert "twenty dollars" in sources.load("https://x.test/a")[2] and asked == ["https://x.test/a"]


def test_a_page_read_in_the_browser_takes_its_title_from_there(monkeypatch):
    notice = b"<html><head><title>Please update your browser</title></head><body>Old</body></html>"
    monkeypatch.setattr(sources, "_fetch", lambda url: (notice, "text/html", "utf-8"))
    monkeypatch.setattr(sources, "rendered", lambda url: '---\ntitle: "Plans: Free and Pro"\n---\n\n' + "Pro costs ten dollars. " * 30)
    assert sources.load("https://x.test/p")[1] == "Plans: Free and Pro"
    assert sources.load("https://x.test/p", "Mine")[1] == "Mine"


@pytest.mark.parametrize("front, title", [
    ('---\ndescription: Prices\n---\n\ntitle: Not this line\n', "Plain title"),           # no title in the front matter
    ('---\ntitle: "Say \\"hi\\" to C:\\\\"\n---\n\n', 'Say "hi" to C:\\'),                  # escapes of a quoted value
    ("---\ndescription: Prices\ntitle: Plans and prices\n---\n\n", "Plans and prices"),
    ("---\ntitle: \"Plans\" explained\n---\n\n", '"Plans" explained'),                       # quotes inside a bare value
    ("---\ntitle: \"\"\n---\n\n", "Plain title"),
])
def test_a_browser_title_comes_only_from_the_front_matter(monkeypatch, front, title):
    plain = b"<html><head><title>Plain title</title></head><body>Old</body></html>"
    monkeypatch.setattr(sources, "_fetch", lambda url: (plain, "text/html", "utf-8"))
    monkeypatch.setattr(sources, "rendered", lambda url: front + "Pro costs ten dollars. " * 30)
    assert sources.load("https://x.test/p")[1] == title


def test_the_unlocker_is_asked_only_when_set_up_and_its_failures_are_quiet(monkeypatch):
    calls, headers = [], {"content-type": "text/html", "x-brd-status-code": "200"}

    def answer(request):
        calls.append((str(request.url), request.headers["authorization"], request.read()))
        return sources.httpx.Response(200, headers=headers, content=b"page")

    client = sources.httpx.Client(transport=sources.httpx.MockTransport(answer))
    monkeypatch.setattr(sources.httpx, "stream", client.stream)
    monkeypatch.delenv("BRIGHTDATA_API_KEY", raising=False)
    monkeypatch.delenv("BRIGHTDATA_ZONE", raising=False)
    monkeypatch.delenv("BRIGHTDATA_API", raising=False)
    assert sources.unlocked("https://x.test/p") is None and calls == []
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "key")
    assert sources.unlocked("https://x.test/p") == (b"page", "text/html", "utf-8")
    assert calls[0][:2] == (sources.UNLOCK_API, "Bearer key") and b"web_unlocker" in calls[0][2]
    monkeypatch.setenv("BRIGHTDATA_API", "https://other.test/request")
    assert sources.unlocked("https://x.test/p") and calls[1][0] == "https://other.test/request"
    headers["x-brd-status-code"] = "403"                                          # the API said 200, the page did not
    assert sources.unlocked("https://x.test/p") is None
    headers.update({"x-brd-status-code": "200", "x-brd-err-code": "ub_bad_endpoint_robots"})
    assert sources.unlocked("https://x.test/p") is None


@pytest.fixture
def site():
    """A web server on this machine: /paper.pdf and /big."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    body = pdf("served over http", "Served")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data, kind = (body, "application/pdf") if self.path == "/paper.pdf" else (b"x" * 50_000, "text/plain")
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_fetch_reads_a_url_and_stops_at_the_size_limit(site, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    source, title, text = sources.load(f"{site}/paper.pdf")
    assert (source, title) == (f"{site}/paper.pdf", "Served") and "served over http" in text
    monkeypatch.setattr(sources, "MAX_FETCH_BYTES", 10_000)
    with pytest.raises(SystemExit, match="is larger than"):
        sources.load(f"{site}/big")
