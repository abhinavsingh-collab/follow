"""Instantly follow-up bot: reply in-thread to leads who never answered.

For each lead in the chosen Instantly campaigns:
  1. skip if bounced / unsubscribed / skipped, or the campaign sequence is still running
     (Instantly's own steps already handle those; set only_after_sequence_completed=false to change)
  2. read the lead's email thread; skip if they replied (any received email, optionally ignoring auto-replies)
  3. count follow-ups already sent by this bot (manual sends, ue_type 3) -> next step in config "followups"
  4. if the last email to them is older than that step's wait_days, reply in the same thread
     from the same inbox (POST /api/v2/emails/reply)

Dry run by default: prints what it would send. Add --send to actually send.

    python instantly_followup.py                 # dry run, all campaigns
    python instantly_followup.py --campaign ID   # one campaign
    python instantly_followup.py --send          # really send

API key: env INSTANTLY_API_KEY (Instantly v2 key with emails:read/all + leads:read scopes).
Writes a report to output/followups.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path

import requests

BASE = "https://api.instantly.ai/api/v2"
ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "followup_config.json"
REPORT = ROOT / "output" / "followups.json"

# Instantly lead status codes
LEAD_ACTIVE, LEAD_PAUSED, LEAD_COMPLETED = 1, 2, 3
LEAD_DEAD = {-1, -2, -3}  # bounced, unsubscribed, skipped
# Instantly email ue_type codes
UE_CAMPAIGN_SENT, UE_RECEIVED, UE_MANUAL_SENT, UE_SCHEDULED = 1, 2, 3, 4


class InstantlyClient:
    def __init__(self, api_key: str, session: requests.Session | None = None):
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    def _call(self, method: str, path: str, **kw) -> dict:
        for attempt in range(5):
            r = self.s.request(method, BASE + path, timeout=60, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Instantly {method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json() if r.content else {}
        raise RuntimeError(f"Instantly {method} {path}: gave up after retries")

    def _pages(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        after = None
        while True:
            p = dict(params or {})
            b = dict(body or {})
            if after:
                (b if method == "POST" else p)["starting_after"] = after
            data = self._call(method, path, params=p or None, json=b if method == "POST" else None)
            yield from data.get("items", [])
            after = data.get("next_starting_after")
            if not after:
                return

    def campaigns(self):
        return self._pages("GET", "/campaigns", params={"limit": 100})

    def leads(self, campaign_id: str):
        return self._pages("POST", "/leads/list", body={"campaign": campaign_id, "limit": 100})

    def emails_for_lead(self, lead_email: str, campaign_id: str | None = None):
        params = {"lead": lead_email, "limit": 100}
        if campaign_id:
            params["campaign_id"] = campaign_id
        return list(self._pages("GET", "/emails", params=params))

    def reply(self, eaccount: str, reply_to_uuid: str, subject: str, text: str) -> dict:
        html = "<div>" + escape(text).replace("\n", "<br>") + "</div>"
        return self._call("POST", "/emails/reply", json={
            "eaccount": eaccount,
            "reply_to_uuid": reply_to_uuid,
            "subject": subject,
            "body": {"text": text, "html": html},
        })


# ---------- pure logic (tested) ----------

def parse_ts(v) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def email_time(e: dict) -> datetime | None:
    return parse_ts(e.get("timestamp_email") or e.get("timestamp_created"))


def render(template: str, lead: dict) -> str:
    vars_ = {k: v for k, v in (lead.get("payload") or {}).items() if v not in (None, "")}
    for k in ("first_name", "last_name", "company_name", "email", "website", "phone"):
        if lead.get(k):
            vars_[k] = lead[k]
    vars_.setdefault("first_name", "there")

    def sub(m):
        key = m.group(1).strip()
        return str(vars_.get(key, vars_.get(key.lower(), "")))

    return re.sub(r"\{\{\s*([^}]+?)\s*\}\}", sub, template)


def reply_subject(subject: str) -> str:
    subject = (subject or "").strip()
    return subject if subject.lower().startswith("re:") else f"Re: {subject}".strip()


def decide(lead: dict, emails: list[dict] | None, cfg: dict, now: datetime) -> dict:
    """Return {"action": "send"|"skip", "reason": ..., and for send: step, reply_to, eaccount, subject, body}."""
    status = lead.get("status")
    if status in LEAD_DEAD:
        return {"action": "skip", "reason": f"lead status {status} (bounced/unsubscribed/skipped)"}
    if cfg.get("only_after_sequence_completed", True) and status in (LEAD_ACTIVE, LEAD_PAUSED):
        return {"action": "skip", "reason": "campaign sequence still running"}
    if (lead.get("email_reply_count") or 0) > 0 and not cfg.get("ignore_auto_replies"):
        return {"action": "skip", "reason": "replied"}
    if emails is None:
        return {"action": "fetch"}

    received = [e for e in emails if e.get("ue_type") == UE_RECEIVED]
    if cfg.get("ignore_auto_replies"):
        received = [e for e in received if not e.get("is_auto_reply")]
    if received:
        return {"action": "skip", "reason": "replied"}

    if any(e.get("ue_type") == UE_SCHEDULED for e in emails):
        return {"action": "skip", "reason": "an email is already scheduled"}
    sent = sorted((e for e in emails if e.get("ue_type") in (UE_CAMPAIGN_SENT, UE_MANUAL_SENT) and email_time(e)),
                  key=email_time)
    if not sent:
        return {"action": "skip", "reason": "nothing sent yet"}

    steps = cfg.get("followups") or []
    done = sum(1 for e in sent if e.get("ue_type") == UE_MANUAL_SENT)
    if done >= len(steps):
        return {"action": "skip", "reason": f"all {len(steps)} follow-ups sent"}

    last = sent[-1]
    step = steps[done]
    age_days = (now - email_time(last)).total_seconds() / 86400
    if age_days < step["wait_days"]:
        return {"action": "skip", "reason": f"last email {age_days:.1f}d ago, follow-up {done + 1} waits {step['wait_days']}d"}

    first_subject = next((e.get("subject") for e in sent if e.get("subject")), "")
    return {
        "action": "send",
        "step": done + 1,
        "reply_to": last.get("id"),
        "eaccount": last.get("eaccount") or last.get("from_address_email"),
        "subject": reply_subject(last.get("subject") or first_subject),
        "body": render(step["body"], lead),
        "last_email_days_ago": round(age_days, 1),
    }


def pick_campaigns(all_campaigns: list[dict], cfg: dict, only: list[str]) -> list[dict]:
    ids = set(only or cfg.get("campaign_ids") or [])
    names = [n.lower() for n in cfg.get("campaign_name_contains") or []]
    out = []
    for c in all_campaigns:
        if ids and c.get("id") not in ids:
            continue
        if names and not any(n in (c.get("name") or "").lower() for n in names):
            continue
        out.append(c)
    return out


# ---------- runner ----------

def run(client, cfg: dict, send: bool, only_campaigns: list[str] | None = None, now: datetime | None = None,
        log=print) -> dict:
    now = now or datetime.now(timezone.utc)
    cap = int(cfg.get("max_sends_per_run", 50))
    report = {"run_at": now.isoformat(), "mode": "send" if send else "dry-run", "sent": [], "would_send": [],
              "errors": [], "skipped": {}}
    campaigns = pick_campaigns(list(client.campaigns()), cfg, only_campaigns or [])
    log(f"{len(campaigns)} campaign(s): " + ", ".join(c.get("name", c.get("id", "?")) for c in campaigns))
    n = 0
    for c in campaigns:
        for lead in client.leads(c["id"]):
            if n >= cap:
                report["stopped_at_cap"] = cap
                return report
            if lead["email"].lower() in {x.lower() for x in cfg.get("exclude_emails") or []}:
                report["skipped"]["excluded"] = report["skipped"].get("excluded", 0) + 1
                continue
            d = decide(lead, None, cfg, now)
            if d["action"] == "fetch":
                try:
                    time.sleep(float(cfg.get("fetch_pause_seconds", 3)))
                    d = decide(lead, client.emails_for_lead(lead["email"], c["id"]), cfg, now)
                except Exception as ex:
                    report["errors"].append({"lead": lead["email"], "error": str(ex)})
                    log(f"ERROR reading thread {lead['email']}: {ex}")
                    continue
            if d["action"] == "skip":
                report["skipped"][d["reason"]] = report["skipped"].get(d["reason"], 0) + 1
                continue
            row = {"campaign": c.get("name"), "lead": lead["email"], **{k: d[k] for k in
                   ("step", "eaccount", "subject", "body", "last_email_days_ago", "reply_to")}}
            n += 1
            if not send:
                report["would_send"].append(row)
                log(f"[dry] follow-up {d['step']} -> {lead['email']} from {d['eaccount']}")
                continue
            try:
                client.reply(d["eaccount"], d["reply_to"], d["subject"], d["body"])
                report["sent"].append(row)
                log(f"sent follow-up {d['step']} -> {lead['email']}")
            except Exception as ex:  # keep going for other leads
                report["errors"].append({**row, "error": str(ex)})
                log(f"ERROR {lead['email']}: {ex}")
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--campaign", action="append", default=[], help="campaign id (repeatable)")
    ap.add_argument("--send", action="store_true", help="actually send (default: dry run)")
    ap.add_argument("--list-campaigns", action="store_true")
    a = ap.parse_args(argv)

    key = os.environ.get("INSTANTLY_API_KEY")
    if not key:
        sys.exit("Set INSTANTLY_API_KEY")
    client = InstantlyClient(key)
    if a.list_campaigns:
        for c in client.campaigns():
            print(c.get("id"), "|", c.get("name"), "| status", c.get("status"))
        return
    cfg = json.loads(Path(a.config).read_text())
    report = run(client, cfg, a.send, a.campaign)
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2))
    done = len(report["sent"] if a.send else report["would_send"])
    print(f"\n{'Sent' if a.send else 'Would send'}: {done} | errors: {len(report['errors'])} | skipped: {report['skipped']}")
    print(f"Report: {REPORT}")


if __name__ == "__main__":
    main()
