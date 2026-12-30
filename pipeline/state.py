"""Pipeline state, saved to pipeline/state.json and committed back to the repo.

The repo is public, so state holds only public embassy addresses, dates,
statuses and the short evidence quote that also goes into the PR. Raw reply
bodies are never stored.

Per-country status:
  queued          nothing sent yet
  awaiting_reply  emailed; waiting RETRY_AFTER_DAYS before the next attempt
  answered        reply parsed with confidence; goes into the next PR
  pr_open         included in an open rtd-travel-check PR
  done            the country is now in data.json
  needs_review    embassy asked a question / unclear answer / PR closed → manual
  exhausted       MAX_ATTEMPTS emails (or searches) without an answer → manual
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from .config import EXCLUDED_CODES, MAX_ATTEMPTS, REDIRECT_EXTRA_ATTEMPTS, STATE_PATH
from .countries import Countries

ACTIVE = {"queued", "awaiting_reply"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def clean_emails(raw: str) -> List[str]:
    """Pull real addresses out of scraped text.

    Drops invisible characters (zero-width spaces, BOMs, soft hyphens, non-breaking
    spaces) that come along when copying from web pages, and splits strings like
    "a@x.org and b@y.org" into separate addresses.
    """
    text = "".join(" " if ch.isspace() else ch for ch in raw if unicodedata.category(ch) != "Cf")
    out: List[str] = []
    for m in EMAIL_RE.findall(text):
        addr = m.strip(".")
        if addr.lower() not in {a.lower() for a in out}:
            out.append(addr)
    return out


def clean_state(state: dict) -> List[str]:
    """Repair addresses saved before clean_emails existed. Returns affected codes.

    An attempt sent to a malformed address never reached the embassy, so it is
    marked bounced; the cleaned address then counts as untried and is retried.
    """
    changed = []
    for code, entry in state["countries"].items():
        dirty = False
        cands = []
        for c in entry["candidate_emails"]:
            fixed = clean_emails(c["email"])
            dirty |= fixed != [c["email"]]
            for e in fixed:
                if e.lower() not in {x["email"].lower() for x in cands}:
                    cands.append({**c, "email": e})
        entry["candidate_emails"] = cands
        for a in entry["attempts"]:
            if clean_emails(a["email"]) != [a["email"]] and not a.get("bounced"):
                a["bounced"] = True
                a["invalid_address"] = True
                dirty = True
        if dirty:
            changed.append(code)
    return changed


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_dt(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load(path: Path = STATE_PATH) -> dict:
    if path.exists():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {"version": 1, "processed_message_ids": [], "countries": {}}


def save(state: dict, path: Path = STATE_PATH) -> None:
    state["processed_message_ids"] = sorted(set(state["processed_message_ids"]))
    state["countries"] = dict(sorted(state["countries"].items()))
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def revive_redirected(state: dict, now: datetime) -> List[str]:
    """Reopen exhausted countries whose embassy gave an address we never emailed.

    Before redirects got their own budget, a redirect arriving on the 3rd email
    was dropped and the country marked exhausted. Returns the codes reopened.
    """
    revived = []
    for code, entry in state["countries"].items():
        counted = sum(1 for a in entry["attempts"] if not a.get("invalid_address"))
        if entry["status"] != "exhausted" or counted >= MAX_ATTEMPTS + REDIRECT_EXTRA_ATTEMPTS:
            continue
        skip = tried_emails(entry) | bounced_emails(entry)
        if any(c["source"] == "embassy_redirect" and c["email"].lower() not in skip
               for c in entry["candidate_emails"]):
            entry["status"] = "awaiting_reply"
            entry["review_reason"] = None
            entry["send_now"] = True
            entry["updated_at"] = iso(now)
            revived.append(code)
    return sorted(revived)


def new_entry(code: str, countries: Countries) -> dict:
    c = countries.by_code[code]
    return {
        "code": code,
        "name": c["name"],
        "display": countries.display(code),
        "status": "queued",
        "candidate_emails": [{"email": e, "source": "state.gov"}
                             for raw in c.get("emails", []) for e in clean_emails(raw)],
        "attempts": [],
        "searches": [],
        "answer": None,
        "review_reason": None,
        "pr_url": None,
        "updated_at": None,
    }


def sync_targets(state: dict, countries: Countries, covered: set, now: datetime) -> List[str]:
    """Add newly-missing countries; mark covered ones done. Returns added codes."""
    added = []
    for code in countries.by_code:
        if code in EXCLUDED_CODES:
            continue
        entry = state["countries"].get(code)
        if code in covered:
            if entry and entry["status"] != "done":
                entry["status"] = "done"
                entry["updated_at"] = iso(now)
            continue
        if entry is None:
            state["countries"][code] = new_entry(code, countries)
            added.append(code)
    return added


SUBJECT_COUNTRY = re.compile(r"Refugee Travel Document(?: holders)?\s*-\s*(.+)$", re.I | re.S)


def country_from_subject(subject: str, countries: Countries) -> Optional[str]:
    m = SUBJECT_COUNTRY.search(re.sub(r"\s+", " ", subject))
    return countries.code_for(m.group(1).strip()) if m else None


def record_sent_history(state: dict, countries: Countries, sent: List[dict]) -> List[str]:
    """Record inquiries found in Gmail's Sent Mail that state doesn't know about yet.

    Covers the January 2025 campaign and anything sent by hand. Each item:
    {"to", "subject", "date" (datetime), "message_id"}. Returns codes that changed.
    """
    known_ids = set(all_message_ids(state))
    changed = []
    for item in sorted(sent, key=lambda x: x["date"]):
        code = country_from_subject(item["subject"], countries)
        entry = state["countries"].get(code) if code else None
        if not entry or not item["to"]:
            continue  # tests ("Country1"), territories, countries already in data.json
        mid = (item.get("message_id") or "").strip() or None
        when = item["date"] if item["date"].tzinfo else item["date"].replace(tzinfo=timezone.utc)
        if mid and mid in known_ids:
            continue
        if any(a["email"].lower() == item["to"].lower() and abs(parse_dt(a["sent_at"]) - when) < timedelta(minutes=10)
               for a in entry["attempts"]):
            continue
        reply = re.match(r"^\s*(re|fwd?):", item["subject"], re.I)
        entry["attempts"].append({
            "email": item["to"],
            "sent_at": iso(when),
            "message_id": mid,
            "kind": "follow_up" if reply else ("retry" if entry["attempts"] else "initial"),
            "source": "gmail_sent",
            "bounced": False,
        })
        entry["attempts"].sort(key=lambda a: a["sent_at"])
        add_candidate(entry, item["to"], "gmail_sent")
        if entry["status"] == "queued":
            entry["status"] = "awaiting_reply"
        if mid:
            known_ids.add(mid)
        changed.append(code)
    return sorted(set(changed))


def tried_emails(entry: dict) -> set:
    return {a["email"].lower() for a in entry["attempts"]}


def bounced_emails(entry: dict) -> set:
    return {a["email"].lower() for a in entry["attempts"] if a.get("bounced")}


def add_candidate(entry: dict, email: str, source: str, first: bool = False) -> bool:
    """Add a known address. first=True (embassy told us to use it) moves it to the front."""
    cleaned = clean_emails(email)
    if len(cleaned) != 1:
        return False
    email = cleaned[0]
    existing = [c for c in entry["candidate_emails"] if c["email"].lower() == email.lower()]
    if existing and not first:
        return False
    if existing:
        entry["candidate_emails"].remove(existing[0])
    item = {"email": email, "source": source}
    if first:
        entry["candidate_emails"].insert(0, item)
    else:
        entry["candidate_emails"].append(item)
    return not existing


def all_message_ids(state: dict) -> Dict[str, str]:
    """Our sent Message-IDs → country code, for threading-based reply matching."""
    out = {}
    for code, entry in state["countries"].items():
        for a in entry["attempts"]:
            if a.get("message_id"):
                out[a["message_id"].strip()] = code
    return out


def email_to_code(state: dict) -> Dict[str, str]:
    out = {}
    for code, entry in state["countries"].items():
        for a in entry["attempts"]:
            out[a["email"].lower()] = code
    return out


def earliest_attempt(state: dict) -> Optional[datetime]:
    dates = [parse_dt(a["sent_at"]) for e in state["countries"].values() for a in e["attempts"]]
    return min(dates) if dates else None
