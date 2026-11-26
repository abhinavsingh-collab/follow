# Instantly follow-ups

`instantly_followup.py` replies in the same thread, from the same inbox, to leads who never answered.

**Rules (per lead):** skip if bounced / unsubscribed / skipped, if the Instantly sequence is still running, if they
replied (any received email), or if an email is already scheduled. Otherwise, the next follow-up in
`followup_config.json` goes out once the last email is older than that step's `wait_days`. Follow-ups already sent are
counted from Instantly itself (manual sends), so re-running is safe and needs no local state.

## Setup
1. Instantly → Settings → Integrations → API Keys: create a **v2** key (scopes: all, or emails + leads + campaigns).
2. Set it as `INSTANTLY_API_KEY` (cloud environment secret, or `export` locally). Allow `api.instantly.ai` on the network.
3. Edit `followup_config.json`: which campaigns (`campaign_ids` or `campaign_name_contains`, empty = all), wait days,
   copy (`{{first_name}}`, `{{company_name}}` or any custom lead variable), `max_sends_per_run`.

## Run
```bash
python instantly_followup.py --list-campaigns   # find campaign ids
python instantly_followup.py                    # dry run: shows who would get what
python instantly_followup.py --send              # send for real
```
Report: `output/followups.json`. Tests: `python -m pytest -q tests`.

Config switches: `only_after_sequence_completed` (default true, so it never overlaps Instantly's own steps),
`ignore_auto_replies` (default false: an out-of-office counts as a reply).
