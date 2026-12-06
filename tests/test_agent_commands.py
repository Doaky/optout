"""Commands an agent uses to work the Needs you list: needs --json, set-status, mail recent."""

from __future__ import annotations

import json
from datetime import date

from sqlmodel import select
from typer.testing import CliRunner

from optout.cli import app
from optout.db import Submission, SubmissionEvent, get_session
from optout.gmail_label import GmailLabeler
from optout.imap_reader import ImapReader
from tests.test_gmail_label import FakeIMAP as FakeGmail
from tests.test_imap_reader import FakeIMAP as FakePlain
from tests.test_status_command import _env, _make_sub, engine  # noqa: F401  (fixtures)

runner = CliRunner()


def _status(engine, slug: str) -> str:  # noqa: F811
    with get_session(engine) as session:
        return session.exec(select(Submission).where(Submission.broker_slug == slug)).one().status


class TestSetStatus:
    def test_did_what_they_asked_starts_a_new_wait(self, _env, engine) -> None:  # noqa: F811
        _make_sub(engine, broker_slug="test-email-broker", status="awaiting_user_input")
        r = runner.invoke(
            app, ["set-status", "test-email-broker", "awaiting_broker_confirmation", "-n", "portal"]
        )
        assert r.exit_code == 0, r.output
        assert _status(engine, "test-email-broker") == "awaiting_broker_confirmation"
        with get_session(engine) as session:
            ev = session.exec(
                select(SubmissionEvent).where(SubmissionEvent.event_type == "status_set")
            ).one()
        assert "awaiting_broker_confirmation" in ev.payload_json
        assert "portal" in ev.payload_json

    def test_close(self, _env, engine) -> None:  # noqa: F811
        _make_sub(engine, broker_slug="test-email-broker", status="awaiting_user_input")
        r = runner.invoke(app, ["set-status", "test-email-broker", "closed"])
        assert r.exit_code == 0, r.output
        assert _status(engine, "test-email-broker") == "closed"

    def test_removed_needs_a_re_search(self, _env, engine) -> None:  # noqa: F811
        _make_sub(engine, broker_slug="test-email-broker", status="awaiting_user_input")
        r = runner.invoke(app, ["set-status", "test-email-broker", "removed"])
        assert r.exit_code == 1
        assert _status(engine, "test-email-broker") == "awaiting_user_input"

    def test_unknown_broker(self, _env) -> None:  # noqa: F811
        r = runner.invoke(app, ["set-status", "nobody", "closed"])
        assert r.exit_code == 1
        assert "No request" in r.output


class TestNeedsJson:
    def test_lists_requests_waiting_on_you_as_plain_json(self, _env, engine) -> None:  # noqa: F811
        _make_sub(
            engine,
            broker_slug="test-email-broker",
            status="awaiting_user_input",
            submitted_days_ago=5,
            deadline_days=25,
        )
        r = runner.invoke(app, ["needs", "--json"])
        assert r.exit_code == 0, r.output
        items = json.loads(r.stdout)  # no banner in front of it
        assert [i["broker"] for i in items] == ["test-email-broker"]
        assert {"kind", "why", "link", "links", "email"} <= set(items[0])

    def test_nothing_to_do(self, _env) -> None:  # noqa: F811
        r = runner.invoke(app, ["needs"])
        assert r.exit_code == 0
        assert "Nothing needs you" in r.output


def test_gmail_recent_mail_searches_one_domain_only():
    fake = FakeGmail()
    with GmailLabeler("u@gmail.com", "pw", "OPTOUT", connect=lambda: fake) as g:
        g.fetch_recent_from("@OneTrust.com", since=date(2026, 12, 5))
        assert g.fetch_recent_from('evil.com" OR in:inbox', since=date(2026, 12, 5)) == []
    searches = [c for c in fake.calls if c[0] == "SEARCH"]
    assert len(searches) == 1
    assert searches[0][2] == '"from:onetrust.com -from:me after:2026/12/05"'
    assert not any(c[0] == "STORE" for c in fake.calls)  # read-only


def test_plain_imap_recent_mail_searches_one_domain_only():
    fake = FakePlain()
    with ImapReader("u@x.example", "pw", "h", connect=lambda: fake) as r:
        assert r.fetch_recent_from("onetrust.com", since=date(2026, 12, 5)) == [b"hello"]
        assert r.fetch_recent_from("not a domain", since=date(2026, 12, 5)) == []
    searches = [c for c in fake.calls if c[0] == "SEARCH"]
    assert searches == [("SEARCH", "SINCE", "05-Dec-2026", "FROM", '"onetrust.com"')]


def test_needs_plain_list(_env, engine) -> None:  # noqa: F811
    _make_sub(engine, broker_slug="test-email-broker", status="awaiting_user_input")
    r = runner.invoke(app, ["needs"])
    assert r.exit_code == 0, r.output
    assert "test-email-broker" in r.output and "1 item(s)" in r.output


def test_mail_recent_prints_parsed_mail(_env, monkeypatch) -> None:  # noqa: F811
    import optout.engine.inbox as inbox

    raw = (
        b"From: Portal <noreply@m.onetrust.com>\r\nSubject: Your code\r\n"
        b"Date: Sun, 06 Dec 2026 10:00:00 +0000\r\nMessage-ID: <c@x>\r\n\r\nCode: 123456\r\n"
    )
    seen = {}

    class Box:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def fetch_recent_from(self, domain, *, since, limit):
            seen.update(domain=domain, limit=limit)
            return [raw]

    monkeypatch.setattr(inbox, "open_mailbox", lambda config: Box())
    r = runner.invoke(app, ["mail", "recent", "--from", "onetrust.com", "--limit", "2"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out[0]["subject"] == "Your code" and "123456" in out[0]["text"]
    assert seen == {"domain": "onetrust.com", "limit": 2}


def test_agent_commands_need_a_config(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for args in (["needs"], ["mail", "recent", "--from", "onetrust.com"]):
        r = runner.invoke(app, args)
        assert r.exit_code == 1, args
