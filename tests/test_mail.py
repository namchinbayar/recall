from email.message import EmailMessage

import pytest

from recall import mail

OWNER = frozenset({"me@example.com"})
PASS = "mx.cloudflare.net; spf=pass; dkim=pass; dmarc=pass"


def message(body="Remember the lease ends in June.", subject="Fwd: Lease", sender="Me <me@example.com>", verdict=PASS,
            html=None, files=()):
    msg = EmailMessage()
    if verdict:
        msg["Authentication-Results"] = verdict
    msg["From"], msg["To"], msg["Subject"] = sender, "keep@recall.example", subject
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for name, kind, data, *inline in files:
        main, sub = kind.split("/")
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name, disposition="inline" if inline else "attachment")
    return msg.as_bytes()


class Kept:
    def __init__(self):
        self.notes, self.pages, self.files = [], [], []

    def take(self, raw, allowed=OWNER):
        return mail.accept(None, raw, allowed, self.text, self.page, self.store)

    def text(self, settings, text, title, tags):
        self.notes.append((title, text, tags))
        return "note:abc", 1

    def page(self, settings, url, title, tags):
        self.pages.append((url, tags))
        return url, 3

    def store(self, settings, source, title, text, tags, extra):
        self.files.append((source, title, text, tags, extra))
        return source, 1


def test_a_mail_from_the_owner_becomes_a_note_titled_by_its_subject():
    kept = Kept()
    result = kept.take(message())
    assert kept.notes == [("Lease", "Remember the lease ends in June.", ["email"])]
    assert result.saved == [{"id": "note:abc", "title": "Lease", "chunks": 1}] and result.originals == []


def test_only_authentic_mail_from_the_owner_is_taken():
    kept = Kept()
    for raw in (message(sender="someone@else.example"),                                      # not the owner
                message(verdict="mx.cloudflare.net; spf=pass; dkim=fail; dmarc=fail"),       # the owner's name, not their mail
                message(verdict=None),                                                       # no verdict at all
                message(verdict="mail.sender.example; dmarc=pass"),                          # a verdict the sender wrote
                message(sender="me@example.com, other@else.example")):
        with pytest.raises(mail.Refused, match="only saves mail from its owner"):
            kept.take(raw)
    with pytest.raises(mail.Refused, match="not set up"):
        kept.take(message(), allowed=frozenset())
    assert kept.notes == []


def test_a_receiver_that_checked_the_mail_itself_is_taken_at_its_word_but_the_owner_rule_stays():
    kept = Kept()
    raw = message(verdict=None)                                                              # no verdict in the mail
    mail.accept(None, raw, OWNER, kept.text, kept.page, kept.store, verified=True)
    assert len(kept.notes) == 1
    with pytest.raises(mail.Refused, match="only saves mail from its owner"):
        mail.accept(None, message(verdict=None, sender="someone@else.example"), OWNER, kept.text, kept.page, kept.store, verified=True)


def test_the_verdict_read_is_the_receivers_own_which_is_the_first():
    forged = EmailMessage()
    forged["Authentication-Results"] = "mx.cloudflare.net; spf=fail; dmarc=fail"             # what the receiver found
    forged["Authentication-Results"] = "mx.cloudflare.net; dmarc=pass"                       # what the sender wrote below it
    forged["From"], forged["Subject"] = "me@example.com", "hello"
    forged.set_content("text")
    with pytest.raises(mail.Refused):
        Kept().take(forged.as_bytes())


def test_a_mail_that_is_one_link_saves_the_page():
    kept = Kept()
    result = kept.take(message(body="https://example.com/article?id=3\n", subject=""))
    assert kept.pages == [("https://example.com/article?id=3", ["email"])] and kept.notes == []
    assert result.saved[0]["chunks"] == 3

    def gone(settings, url, title, tags):
        raise SystemExit("no text extracted from https://example.com/x")

    with pytest.raises(mail.Refused, match="could not save that page"):
        mail.accept(None, message(body="https://example.com/x"), OWNER, kept.text, gone, kept.store)


def test_an_html_only_mail_is_read_as_text_and_a_missing_subject_takes_the_first_line():
    msg = EmailMessage()
    msg["Authentication-Results"], msg["From"] = PASS, "me@example.com"
    msg.set_content("<html><body><p>The router password hint is on the fridge.</p><p>Ask Sam.</p></body></html>", subtype="html")
    kept = Kept()
    kept.take(msg.as_bytes())
    title, text, _ = kept.notes[0]
    assert "on the fridge" in text and "<p>" not in text and title.startswith("The router password hint")


def test_files_are_kept_each_as_a_source_with_its_original():
    kept = Kept()
    files = [("receipt 2026.txt", "text/plain", b"Total paid: 41.20"),
             ("photo.png", "image/png", b"\x89PNG" + b"0" * 50_000),
             ("logo.png", "image/png", b"\x89PNG" + b"0" * 900, True),                       # a signature's picture
             ("huge.bin", "application/octet-stream", b"0" * (mail.MAX_ATTACHMENT_BYTES + 1)),
             ("keys.txt", "text/plain", b"DATABASE=postgres://app:hunter2secret@db.example.com/app")]
    result = kept.take(message(files=files))
    assert [f[1] for f in kept.files] == ["receipt 2026.txt", "photo.png"]
    source, title, text, tags, extra = kept.files[0]
    assert source.startswith("mail:") and tags == ["email", "attachment"]
    assert 'mailed to recall with "Lease"' in text and "Total paid: 41.20" in text
    assert extra["original"] == {"key": f"mail/{source[5:]}/receipt-2026.txt", "filename": "receipt 2026.txt",
                                 "content_type": "text/plain", "size": 17}
    assert [(o.key, o.data[:4]) for o in result.originals] == [(extra["original"]["key"], b"Tota"),
                                                               (kept.files[1][4]["original"]["key"], b"\x89PNG")]
    assert kept.notes[0][1].endswith("Attached: receipt 2026.txt, photo.png, huge.bin, keys.txt")
    assert len(result.skipped) == 2 and "larger than 10 MB" in result.skipped[0] and "secret" in result.skipped[1]


def test_without_somewhere_to_keep_files_an_attachment_is_saved_by_its_text_alone():
    kept = Kept()
    result = mail.accept(None, message(files=[("a.txt", "text/plain", b"Total paid: 41.20")]), OWNER,
                         kept.text, kept.page, kept.store, keep_files=False)
    assert kept.files[0][4] is None and "Total paid" in kept.files[0][2] and result.originals == []


def test_a_secret_in_the_text_or_an_empty_mail_is_refused():
    def refuse(settings, text, title, tags):
        raise ValueError("not saved: this looks like it holds a secret (API key, line 1).")

    with pytest.raises(mail.Refused, match="holds a secret"):
        mail.accept(None, message(), OWNER, refuse, None, None)
    with pytest.raises(mail.Refused, match="nothing in this mail"):
        Kept().take(message(body="  "))
