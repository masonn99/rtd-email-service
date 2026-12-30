"""Decides, per country, whether to email now and to which address. No I/O."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, Tuple

from .config import MAX_ATTEMPTS, MAX_SEARCHES_PER_COUNTRY, REDIRECT_EXTRA_ATTEMPTS, RETRY_AFTER_DAYS
from .state import ACTIVE, bounced_emails, parse_dt, tried_emails

Recipient = Tuple[str, str, str]  # (email, kind, source); kind: initial | retry | follow_up


def is_due(entry: dict, now: datetime) -> bool:
    """True when this country should get its next email this run."""
    if entry["status"] not in ACTIVE or entry.get("reply_pending"):
        return False  # finished, or a reply arrived that we haven't been able to read yet
    if not entry["attempts"]:
        return True
    last = entry["attempts"][-1]
    if last.get("bounced") or entry.get("send_now"):
        return True
    return now - parse_dt(last["sent_at"]) >= timedelta(days=RETRY_AFTER_DAYS)


def counted_attempts(entry: dict) -> int:
    """Emails that could have reached someone (sends to malformed addresses don't count)."""
    return sum(1 for a in entry["attempts"] if not a.get("invalid_address"))


def out_of_attempts(entry: dict) -> bool:
    return counted_attempts(entry) >= MAX_ATTEMPTS


def next_untried(entry: dict) -> Optional[Recipient]:
    """First known address we have not emailed yet."""
    skip = tried_emails(entry) | bounced_emails(entry)
    kind = "retry" if entry["attempts"] else "initial"
    for c in entry["candidate_emails"]:
        if c["email"].lower() not in skip:
            return c["email"], kind, c["source"]
    return None


def follow_up(entry: dict) -> Optional[Recipient]:
    """Re-send to the last working address, at most once per address."""
    for a in reversed(entry["attempts"]):
        if a.get("bounced"):
            continue
        already = any(
            x["kind"] == "follow_up" and x["email"].lower() == a["email"].lower()
            for x in entry["attempts"]
        )
        return None if already else (a["email"], "follow_up", a["source"])
    return None


def redirect_recipient(entry: dict) -> Optional[Recipient]:
    """Next email for an embassy-supplied address, even once MAX_ATTEMPTS is used up.

    An embassy pointing us at a new address is real progress, so it gets its own
    small budget (first email plus one follow-up) instead of being cut off.
    """
    if counted_attempts(entry) >= MAX_ATTEMPTS + REDIRECT_EXTRA_ATTEMPTS:
        return None
    rec = next_untried(entry)
    if rec and rec[2] == "embassy_redirect":
        return rec
    rec = follow_up(entry)
    if rec and rec[2] == "embassy_redirect":
        return rec
    return None


def can_search(entry: dict) -> bool:
    return len(entry.get("searches", [])) < MAX_SEARCHES_PER_COUNTRY
