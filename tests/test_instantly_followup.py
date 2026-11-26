from datetime import datetime, timedelta, timezone

from instantly_followup import decide, render, reply_subject, run

NOW = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
CFG = {"only_after_sequence_completed": True, "max_sends_per_run": 10,
       "followups": [{"wait_days": 3, "body": "Hi {{first_name}}, bump"}, {"wait_days": 5, "body": "last one"}]}


def ago(days):
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def sent(days, ue=1, subject="Collab with MPL", id_="e1"):
    return {"id": id_, "ue_type": ue, "timestamp_email": ago(days), "subject": subject, "eaccount": "me@mpl.gg"}


LEAD = {"email": "a@x.com", "first_name": "Asha", "status": 3, "email_reply_count": 0}


def test_skips_dead_running_and_replied_leads():
    assert decide({**LEAD, "status": -2}, None, CFG, NOW)["action"] == "skip"
    assert decide({**LEAD, "status": 1}, None, CFG, NOW)["reason"] == "campaign sequence still running"
    assert decide({**LEAD, "email_reply_count": 1}, None, CFG, NOW)["reason"] == "replied"
    assert decide(LEAD, None, CFG, NOW)["action"] == "fetch"
    assert decide(LEAD, [sent(10), {"ue_type": 2, "timestamp_email": ago(9)}], CFG, NOW)["reason"] == "replied"


def test_first_followup_after_wait():
    assert decide(LEAD, [sent(2)], CFG, NOW)["action"] == "skip"
    d = decide(LEAD, [sent(4)], CFG, NOW)
    assert d["action"] == "send" and d["step"] == 1
    assert d["subject"] == "Re: Collab with MPL" and d["body"] == "Hi Asha, bump"
    assert d["eaccount"] == "me@mpl.gg" and d["reply_to"] == "e1"


def test_second_followup_and_stop():
    emails = [sent(10), sent(6, ue=3, subject="Re: Collab with MPL", id_="e2")]
    d = decide(LEAD, emails, CFG, NOW)
    assert d["step"] == 2 and d["reply_to"] == "e2" and d["subject"] == "Re: Collab with MPL"
    emails.append(sent(1, ue=3, id_="e3"))
    assert decide(LEAD, emails, CFG, NOW)["reason"] == "all 2 follow-ups sent"


def test_auto_reply_can_be_ignored():
    emails = [sent(5), {"ue_type": 2, "is_auto_reply": 1, "timestamp_email": ago(5)}]
    assert decide(LEAD, emails, CFG, NOW)["reason"] == "replied"
    cfg = {**CFG, "ignore_auto_replies": True}
    assert decide({**LEAD, "email_reply_count": 1}, emails, cfg, NOW)["action"] == "send"


def test_render_and_subject():
    assert render("Hi {{first_name}} at {{ company }}", {"payload": {"company": "Acme"}}) == "Hi there at Acme"
    assert reply_subject("re: hello") == "re: hello"


class FakeClient:
    def __init__(self):
        self.replies = []

    def campaigns(self):
        return [{"id": "c1", "name": "Creators Nov"}, {"id": "c2", "name": "Other"}]

    def leads(self, cid):
        return [LEAD, {**LEAD, "email": "b@x.com", "email_reply_count": 2}]

    def emails_for_lead(self, email, cid):
        return [sent(4)]

    def reply(self, *a):
        self.replies.append(a)


def test_run_dry_and_send():
    cfg = {**CFG, "campaign_name_contains": ["creators"]}
    c = FakeClient()
    r = run(c, cfg, send=False, now=NOW, log=lambda *_: None)
    assert len(r["would_send"]) == 1 and not c.replies and r["skipped"] == {"replied": 1}
    r = run(c, cfg, send=True, now=NOW, log=lambda *_: None)
    assert len(r["sent"]) == 1 and c.replies[0][:3] == ("me@mpl.gg", "e1", "Re: Collab with MPL")
