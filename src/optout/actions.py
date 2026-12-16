"""State-changing actions shared by the CLI and the local web UI."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlmodel import Session

from .db import Submission, db_path, list_submissions, record_event, update_status

REPLY_OUTCOMES = {
    "deleted": ("confirmed", "confirmation_received"),
    "denied": ("rejected", "rejection_received"),
    "need-info": ("awaiting_user_input", "broker_acknowledged"),
    # An autoresponder is not an answer: record it, leave the status and deadline alone.
    "auto-reply": (None, "broker_acknowledged"),
}
_REPLY_MESSAGES = {
    "deleted": "Recorded as the broker's word. Shown as removed only after a re-search.",
    "denied": "Recorded as: broker said no. Run escalate for an appeal draft.",
    "need-info": "Recorded. They want more information; reply to them directly.",
    "auto-reply": "Recorded as an automated reply. The deadline keeps running.",
}
ESCALATION_KINDS = ("followup", "appeal", "complaint", "clarify")


# A reply never moves a request backwards: once the broker has confirmed (or we've
# verified removal), a later autoresponder or "need info" doesn't undo that.
_SETTLED = frozenset({"confirmed", "removed"})


# Your own steps on a request: a broker's email from before one of these is out of date.
_YOUR_STEPS = ("form_submitted", "escalation_sent", "status_set")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _stale(session: Session, sub: Submission, received: datetime) -> bool:
    """Has something been done on this request since this email was received?"""
    from .db import list_events

    return any(
        e.event_type in _YOUR_STEPS and _aware(e.created_at) > _aware(received)
        for e in list_events(session, sub.id)
    )


def _answered_since(session: Session, sub: Submission, received: datetime) -> bool:
    """Was this acknowledgement received after the broker's last "action needed" email?
    ("Verify your email", then "we're processing it": the verification was done.)"""
    from sqlmodel import select

    from .db import InboxMessage

    asks = session.exec(
        select(InboxMessage.received_at).where(
            InboxMessage.submission_id == sub.id, InboxMessage.kind == "need-info"
        )
    ).all()
    return bool(asks) and all(a is not None and _aware(a) < _aware(received) for a in asks)


def apply_outcome(
    session: Session,
    sub: Submission,
    outcome: str,
    note: str | None,
    source: str,
    received: datetime | None = None,
) -> None:
    """Apply a broker's answer to one request. Never sets 'removed'. *received* is when
    their email arrived: an "action needed" from before your latest step is out of date."""
    if outcome not in REPLY_OUTCOMES:
        raise ValueError("Outcome must be: deleted, denied, need-info, or auto-reply.")
    status, event = REPLY_OUTCOMES[outcome]
    note = (note or "").strip()[:200]
    if received is not None and outcome == "need-info" and _stale(session, sub, received):
        status = None
    if (
        received is not None
        and outcome == "auto-reply"
        and sub.status == "awaiting_user_input"
        and _answered_since(session, sub, received)
    ):
        status = "awaiting_broker_confirmation"
    if status is not None and sub.status not in _SETTLED:
        update_status(
            session, sub, status, failure_reason=note or None if outcome != "deleted" else None
        )
    record_event(session, sub, event, {"source": source, "note": note})


def record_reply(session: Session, slug: str, outcome: str, note: str | None) -> str:
    """Record a broker's answer on its latest request. Raises ValueError on bad input."""
    if outcome not in REPLY_OUTCOMES:
        raise ValueError("Outcome must be: deleted, denied, need-info, or auto-reply.")
    subs = list_submissions(session, broker_slug=slug)
    if not subs:
        raise ValueError(f"No request on record for '{slug}'.")
    sub = max(subs, key=lambda x: x.created_at)
    if sub.status in _SETTLED and outcome != "deleted":
        # The user is telling us explicitly; respect it even over an earlier confirmation.
        status, _event = REPLY_OUTCOMES[outcome]
        if status is not None:
            update_status(session, sub, status, failure_reason=(note or "").strip()[:200] or None)
    apply_outcome(session, sub, outcome, note, "user_reported")
    return _REPLY_MESSAGES[outcome]


# Statuses a person may set by hand (dashboard buttons, `optout set-status`). Never
# "removed": only a re-search can show that.
SETTABLE_STATUSES = (
    "awaiting_broker_confirmation",
    "confirmed",
    "awaiting_user_input",
    "rejected",
    "failed",
    "closed",
)
_STATUS_AS_REPLY = {
    "confirmed": "deleted",
    "rejected": "denied",
    "awaiting_user_input": "need-info",
}


def set_status(session: Session, slug: str, status: str, note: str | None = None) -> str:
    """A person correcting a request's status. Returns the status it had before.
    Raises ValueError on a status that can't be set by hand or a broker with no request."""
    if status not in SETTABLE_STATUSES:
        raise ValueError("Status must be one of: " + ", ".join(SETTABLE_STATUSES) + ".")
    subs = list_submissions(session, broker_slug=slug)
    if not subs:
        raise ValueError(f"No request on record for '{slug}'.")
    sub = max(subs, key=lambda x: x.created_at)
    before = sub.status
    if status in _STATUS_AS_REPLY:
        record_reply(session, slug, _STATUS_AS_REPLY[status], note)
    else:
        update_status(session, sub, status)
    data = {"from": before, "to": status}
    if note:
        data["note"] = note.strip()[:200]
    record_event(session, sub, "status_set", data)
    return before


def record_escalation_sent(session: Session, slug: str, kind: str) -> None:
    if kind not in ESCALATION_KINDS:
        raise ValueError("Kind must be followup, appeal, complaint, or clarify.")
    subs = list_submissions(session, broker_slug=slug)
    if not subs:
        raise ValueError(f"No request on record for '{slug}'.")
    latest = max(subs, key=lambda x: x.created_at)
    record_event(session, latest, "escalation_sent", {"kind": kind})


def drafts_dir() -> Path:
    return db_path().parent / "drafts"


def list_drafts() -> list[Path]:
    d = drafts_dir()
    return sorted(d.glob("*.txt")) if d.exists() else []


DRAFT_KIND_TITLES = {
    "followup": "Follow-up",
    "appeal": "Appeal",
    "complaint": "Complaint",
    "clarify": "Clarification",
}


def draft_info(name: str) -> tuple[str, str]:
    """(broker slug, kind) from a draft's file name, e.g. acme-data-followup-20261124.txt."""
    import re

    m = re.fullmatch(r"(.+)-(followup|appeal|complaint|clarify)-\d{8}\.txt", name)
    return (m.group(1), m.group(2)) if m else ("", "")


def draft_title(name: str, broker_names: dict[str, str]) -> str:
    """A readable title for a draft: "Follow-up to ACE Agents Inc."."""
    slug, kind = draft_info(name)
    if not kind:
        return name
    return f"{DRAFT_KIND_TITLES[kind]} to {broker_names.get(slug, slug)}"


def file_sent_drafts(slug: str, kind: str) -> int:
    """Move a broker's drafts of this kind into drafts/sent once you've sent one, so the
    list shows only what's still to send. Returns how many were moved."""
    moved = 0
    done = drafts_dir() / "sent"
    for p in list_drafts():
        if draft_info(p.name) == (slug, kind):
            done.mkdir(parents=True, exist_ok=True)
            p.replace(done / p.name)
            moved += 1
    return moved


def _safe_name(text: str) -> str:
    import re

    return re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")[:60] or "broker"


def _broker_or_stub(slug: str):
    """The broker definition, or a bare stand-in for a company logged by hand."""
    from .brokers.registry import get_broker
    from .brokers.schema import BrokerDef

    try:
        return get_broker(slug)
    except KeyError:
        return BrokerDef(
            slug=slug,
            name=slug.title(),
            domain=slug,
            category="unlisted",
            method="manual",
            legal_basis=[],
            statutory_response_days=45,
        )


def _write_draft(config, sub, broker, kind: str, now) -> Path:
    import os

    from .config import user_tz
    from .engine.escalation import make_draft
    from .engine.methods.email import _contact_email

    draft = make_draft(
        kind,
        sub,
        broker,
        config.profile,
        contact_email=_contact_email(config, broker, config.profile),
        tz=user_tz(config),
        now=now,
    )
    d = drafts_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{_safe_name(broker.slug)}-{kind}-{now:%Y%m%d}.txt"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"To: {draft.to}\nSubject: {draft.subject}\n\n{draft.body}")
    return path


def auto_draft_kind(slug: str) -> str:
    """Which email fits this request: an appeal if they refused, a clarification if the
    last thing they sent was an automatic reply, otherwise a plain follow-up."""
    from sqlmodel import select

    from .db import InboxMessage, get_session

    with get_session() as session:
        subs = list_submissions(session, broker_slug=slug)
        if not subs:
            raise ValueError(f"No request on record for '{slug}'.")
        sub = max(subs, key=lambda x: x.created_at)
        if sub.status == "rejected":
            return "appeal"
        last = session.exec(
            select(InboxMessage)
            .where(InboxMessage.submission_id == sub.id)
            .order_by(InboxMessage.received_at.desc())  # type: ignore[union-attr]
        ).first()
        return "clarify" if last is not None and last.kind == "auto-reply" else "followup"


def write_draft_now(config, slug: str, kind: str, now) -> Path:
    """Write a draft for the broker's latest request right now, whatever the deadline."""
    from .db import get_session

    if kind not in ESCALATION_KINDS:
        raise ValueError("Unknown draft type.")
    with get_session() as session:
        subs = list_submissions(session, broker_slug=slug)
        if not subs:
            raise ValueError(f"No request on record for '{slug}'.")
        sub = max(subs, key=lambda x: x.created_at)
    return _write_draft(config, sub, _broker_or_stub(slug), kind, now)


def write_escalation_drafts(config, now) -> list[tuple[str, str, str]]:
    """Write drafts for overdue/refused requests. Returns (kind, broker name, path)."""
    import json

    from .db import get_session, list_events
    from .engine.escalation import stage_for

    written: list[tuple[str, str, str]] = []
    with get_session() as session:
        for sub in list_submissions(session):
            sent_kinds = [
                json.loads(e.payload_json).get("kind", "")
                for e in list_events(session, sub.id)
                if e.event_type == "escalation_sent"
            ]
            kind = stage_for(sub, sent_kinds, now)
            if not kind:
                continue
            broker = _broker_or_stub(sub.broker_slug)
            path = _write_draft(config, sub, broker, kind, now)
            written.append((kind, broker.name, str(path)))
    return written
