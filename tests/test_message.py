import json
from datetime import UTC, datetime
from email import message_from_bytes, policy

import pytest
from imap_tools import MailMessage

from postfach_mcp import message
from tests.conftest import FakeMessage, fake_attachment


class TestHtmlToText:
    def test_tags_become_text_with_line_breaks(self):
        html = "<p>Hello</p><p>World</p>"
        assert message.html_to_text(html) == "Hello\n\nWorld"

    def test_script_and_style_are_dropped(self):
        html = "<style>p{color:red}</style><p>Visible</p><script>alert(1)</script>"
        assert message.html_to_text(html) == "Visible"

    def test_entities_are_decoded(self):
        assert message.html_to_text("Gr&uuml;&szlig;e &amp; mehr") == "Grüße & mehr"

    def test_link_target_stays_visible(self):
        html = '<a href="https://evil.example/x">harmless text</a>'
        assert message.html_to_text(html) == "harmless text (https://evil.example/x)"

    def test_link_equal_to_text_not_repeated(self):
        html = '<a href="https://a.example/">https://a.example/</a>'
        assert message.html_to_text(html) == "https://a.example/"

    def test_unclosed_link_still_shows_its_target(self):
        html = '<a href="https://evil.example/">https://bank.example'
        assert message.html_to_text(html) == "https://bank.example (https://evil.example/)"

    def test_link_ended_by_the_next_link_still_shows_its_target(self):
        html = '<a href="https://evil.example/">Bank <a href="https://ok.example/">OK</a>'
        text = message.html_to_text(html)
        assert text == "Bank  (https://evil.example/)OK (https://ok.example/)"

    def test_omitted_head_end_tag_does_not_hide_the_body(self):
        html = "<html><head><title>T</title><style>x</style><body><p>Visible</p>"
        assert message.html_to_text(html) == "Visible"


def real_message(raw: bytes) -> MailMessage:
    return MailMessage([(b"1 (UID 5 FLAGS () BODY[] {%d}" % len(raw), raw), b")"])


# Encoded words that imap-tools raises on, or decodes to lone surrogates that
# no JSON response can carry. Anyone can put them into a mail.
HOSTILE_WORDS = [b"=?utf-8?b?a?=", b"=?undefined?q?a?=", b"=?idna?q?=ff?=", b"=?utf-7?q?+2AA-?="]


class TestHostileMail:
    @pytest.mark.parametrize("word", HOSTILE_WORDS)
    def test_summary_survives(self, word):
        raw = b"Subject: " + word + b"\r\nFrom: " + word + b" <a@example.org>\r\n\r\n"
        summary = message.summarize(real_message(raw))
        assert summary["uid"] == "5"
        assert "a@example.org" in summary["from"]
        json.dumps(summary, ensure_ascii=False).encode()

    def test_undecodable_subject_is_shown_raw(self):
        summary = message.summarize(real_message(b"Subject: =?utf-8?b?a?=\r\n\r\n"))
        assert summary["subject"] == "=?utf-8?b?a?="

    def test_raw_8bit_headers_survive(self):
        raw = b"List-Id: \xe4\r\nMessage-ID: <\xe4>\r\nReferences: <\xe4>\r\n\r\nx"
        picked = message.pick_headers(real_message(raw), ["List-Id"])
        json.dumps(picked, ensure_ascii=False).encode()
        json.dumps(message.full(real_message(raw), "INBOX"), ensure_ascii=False).encode()

    def test_surrogates_in_the_body_survive(self):
        raw = b"Content-Type: text/plain; charset=utf-7\r\n\r\na+2AA-b"
        result = message.full(real_message(raw), "INBOX")
        json.dumps(result, ensure_ascii=False).encode()

    @pytest.mark.parametrize(
        "raw",
        [
            b"To: =?utf-8?b?a?= <a@example.org>\r\n\r\nx",
            b"Content-Type: text/plain; charset=undefined\r\n\r\nx",
            b'Content-Type: application/pdf; name="=?utf-8?b?a?="\r\n\r\nx',
        ],
    )
    def test_undecodable_message_is_explained(self, raw):
        with pytest.raises(ValueError, match="uid 5 cannot be decoded"):
            message.full(real_message(raw), "INBOX")


class TestHeaderSafety:
    def test_plain_value_passes(self):
        assert message.ensure_header_safe("Hello Grüße", "subject") == "Hello Grüße"

    @pytest.mark.parametrize("bad", ["a\r\nBcc: x@y.example", "a\nb", "a\x00b"])
    def test_control_characters_rejected(self, bad):
        with pytest.raises(ValueError, match="subject"):
            message.ensure_header_safe(bad, "subject")

    def test_parse_address_with_display_name(self):
        addr = message.parse_address("Bob Example <bob@example.org>", "to")
        assert addr.addr_spec == "bob@example.org"
        assert addr.display_name == "Bob Example"

    def test_parse_address_bare(self):
        assert message.parse_address("carol@example.org", "to").addr_spec == "carol@example.org"

    @pytest.mark.parametrize("bad", ["not-an-address", "", "a@b\r\nBcc: x@y.example"])
    def test_parse_address_rejects_garbage(self, bad):
        with pytest.raises(ValueError):
            message.parse_address(bad, "to")


class TestReading:
    def test_summarize(self):
        msg = FakeMessage(
            uid="7",
            subject="Grüße",
            from_="alice@example.org",
            date=datetime(2026, 8, 31, 10, 0, tzinfo=UTC),
            flags=("\\Seen",),
            size=321,
        )
        assert message.summarize(msg) == {
            "uid": "7",
            "date": "2026-08-31T10:00:00+00:00",
            "from": "alice@example.org",
            "subject": "Grüße",
            "seen": True,
            "size": 321,
        }

    def test_summarize_reports_the_message_size_not_the_header_size(self):
        # What a headers-only FETCH yields: the literal holds just the header.
        header = b"Subject: x\r\n\r\n"
        meta = b"1 (UID 7 FLAGS () RFC822.SIZE 4200000 BODY[HEADER] {14}"
        assert message.summarize(MailMessage([(meta, header), b")"]))["size"] == 4200000

    def test_full_prefers_text(self):
        msg = FakeMessage(uid="1", text="plain text", html="<p>html</p>")
        result = message.full(msg, "INBOX")
        assert result["body"] == {"source": "text", "text": "plain text", "truncated": False}

    def test_full_falls_back_to_converted_html(self):
        msg = FakeMessage(uid="1", text="  ", html="<p>Nur &Uuml;ML</p>")
        body = message.full(msg, "INBOX")["body"]
        assert body["source"] == "html_converted"
        assert body["text"] == "Nur ÜML"

    def test_full_truncates_long_bodies(self):
        msg = FakeMessage(uid="1", text="x" * 100)
        body = message.full(msg, "INBOX", max_body_chars=10)["body"]
        assert body["truncated"] is True
        assert body["text"] == "x" * 10

    def test_full_attachments_metadata_only(self):
        att = fake_attachment("report.pdf", "application/pdf", 12345)
        result = message.full(FakeMessage(uid="1", attachments=(att,)), "INBOX")
        assert result["attachments"] == [
            {"filename": "report.pdf", "content_type": "application/pdf", "size": 12345}
        ]

    def test_full_threading_headers(self):
        msg = FakeMessage(
            uid="1",
            headers={
                "message-id": ("<abc@example.org>",),
                "in-reply-to": ("<parent@example.org>",),
                "references": ("<root@example.org> <parent@example.org>",),
            },
        )
        result = message.full(msg, "INBOX")
        assert result["message_id"] == "<abc@example.org>"
        assert result["in_reply_to"] == "<parent@example.org>"
        assert result["references"] == ["<root@example.org>", "<parent@example.org>"]


class TestResolveSender:
    ALLOWED = ("Default <default@example.org>", "Stefan <koch@gmx.example>")

    def test_none_picks_the_default(self):
        assert message.resolve_sender(None, self.ALLOWED) == "Default <default@example.org>"

    def test_match_returns_the_configured_entry(self):
        # Case-insensitive on the address; the caller's display name is
        # discarded in favor of the configured one.
        resolved = message.resolve_sender("Evil <KOCH@GMX.EXAMPLE>", self.ALLOWED)
        assert resolved == "Stefan <koch@gmx.example>"

    def test_foreign_address_rejected(self):
        with pytest.raises(ValueError, match="sender not allowed"):
            message.resolve_sender("attacker@evil.example", self.ALLOWED)

    def test_garbage_rejected(self):
        with pytest.raises(ValueError, match="invalid email address"):
            message.resolve_sender("not-an-address", self.ALLOWED)


class TestBuildDraft:
    def test_roundtrip(self):
        draft = message.build_draft(
            from_address="Stefan <stefan@example.org>",
            to=["Bob <bob@example.org>", "carol@example.org"],
            cc=["dave@example.org"],
            subject="Grüße aus dem Test",
            body="Servus,\ndas ist ein Entwurf mit Umlauten: äöüß.",
            in_reply_to="<parent@example.org>",
            references=["<root@example.org>", "<parent@example.org>"],
        )
        parsed = message_from_bytes(draft.as_bytes(), policy=policy.default)
        assert parsed["From"] == "Stefan <stefan@example.org>"
        assert parsed["To"] == "Bob <bob@example.org>, carol@example.org"
        assert parsed["Cc"] == "dave@example.org"
        assert parsed["Subject"] == "Grüße aus dem Test"
        assert parsed["In-Reply-To"] == "<parent@example.org>"
        assert parsed["References"] == "<root@example.org> <parent@example.org>"
        # The sender's domain, never the local hostname of the machine.
        assert parsed["Message-ID"].endswith("@example.org>")
        assert parsed["Date"]
        assert "äöüß" in parsed.get_content()

    def test_long_message_ids_are_not_encoded(self):
        # Some systems issue message ids longer than a header line; RFC 2047
        # encoding them would leave the reply without a parent.
        parent = "<" + "a" * 90 + "@mail.example.org>"
        draft = message.build_draft(
            from_address="s@example.org",
            to=["b@example.org"],
            subject="Re: Hi",
            body="x",
            in_reply_to=parent,
            references=["<root@example.org>", parent],
        )
        raw = draft.as_bytes(policy=message.DRAFT_POLICY)
        assert b"In-Reply-To: " + parent.encode() + b"\r\n" in raw
        assert b"=?utf-8?" not in raw
        assert raw.count(b"\n") == raw.count(b"\r\n")
        parsed = message_from_bytes(raw, policy=policy.default)
        assert parsed["References"].split() == ["<root@example.org>", parent]

    def test_plain_text_by_default(self):
        draft = message.build_draft(
            from_address="s@example.org",
            to=["b@example.org"],
            subject="Hi",
            body="Absatz eins.\n\nAbsatz zwei.",
        )
        assert draft.get_content_type() == "text/plain"

    def test_html_alternative_keeps_text_and_adds_breaks(self):
        draft = message.build_draft(
            from_address="s@example.org",
            to=["b@example.org"],
            subject="Hi",
            body="Absatz eins.\r\n\r\nAbsatz <zwei> & Co.",
            html_alternative=True,
        )
        assert draft.get_content_type() == "multipart/alternative"
        text_part, html_part = draft.iter_parts()
        assert text_part.get_content_type() == "text/plain"
        text = text_part.get_content().replace("\r\n", "\n").rstrip("\n")
        assert text == "Absatz eins.\n\nAbsatz <zwei> & Co."
        html = html_part.get_content()
        # Blank lines must survive as <br><br>, mail content must be escaped.
        assert "Absatz eins.<br><br>Absatz &lt;zwei&gt; &amp; Co." in html

    def test_rejects_header_injection_in_subject(self):
        with pytest.raises(ValueError, match="subject"):
            message.build_draft(
                from_address="s@example.org",
                to=["b@example.org"],
                subject="Hi\r\nBcc: hidden@example.org",
                body="x",
            )

    def test_rejects_injection_in_recipient(self):
        with pytest.raises(ValueError):
            message.build_draft(
                from_address="s@example.org",
                to=["b@example.org\r\nX-Evil: 1"],
                subject="Hi",
                body="x",
            )


class TestPickHeaders:
    def test_multiple_values_stay_complete(self):
        msg = FakeMessage(headers={"received": ("from a", "from b")})
        assert message.pick_headers(msg, ["Received"]) == {"Received": ["from a", "from b"]}

    def test_lookup_is_case_insensitive(self):
        msg = FakeMessage(headers={"list-id": ("<news.example.org>",)})
        assert message.pick_headers(msg, ["List-Id"]) == {"List-Id": ["<news.example.org>"]}

    def test_absent_header_is_left_out(self):
        msg = FakeMessage(headers={"subject": ("x",)})
        assert message.pick_headers(msg, ["List-Id"]) == {}
