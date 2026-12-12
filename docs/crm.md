# Asking your own CRM before an email leaves

Optional, and off by default. If your company keeps its opt-outs in one CRM
service that several tools share, Harvey can ask it before every email, so
someone who told another tool to stop does not hear from this one.

## What it does

Before an email leaves the Outbox, cold or reply, and after every other check
has passed, Harvey asks the CRM two things:

1. which legal entity the CRM campaign sends as
   (`GET /crm/api/campaigns/<campaign_id>/send-identity`, asked once and
   remembered while Harvey runs);
2. whether the address, or its domain, is opted out for that entity
   (`GET /crm/api/suppression/check`).

| The CRM says | Harvey does |
|---|---|
| not blocked | sends as usual |
| blocked | cancels the email; the Outbox shows "CRM: this person or their company opted out" |
| nothing clear (cannot be reached, an error, an unreadable answer, a refused campaign), or a setting is missing | holds the email as approved and asks again next cycle; the Outbox shows why |

Unknown is never permission. Harvey sends nothing it could not ask about.

Harvey only reads from the CRM here. It sends the address and its domain,
nothing else about the person.

## Turning it on

In the config file Harvey reads (`harvey.local.yaml` if you trained Harvey,
else `harvey.yaml`):

```yaml
compliance:
  crm:
    enabled: true
    base_url: "http://127.0.0.1:8091"
    campaign_id: "<the CRM campaign's id>"
```

In `.env`, this app's own CRM key (never the CRM's shared token, and never in
a config file, a log or a chat):

```
CRM_APP_TOKEN=
```

## Limits

- Native providers only (gmail, microsoft, smtp). While the check is on,
  Harvey deploys nothing to Instantly: Instantly sends on its own schedule,
  so Harvey could not ask the CRM before each email.
- Harvey's own stop rules are unchanged and still apply first: its
  do-not-contact list, stop-on-reply, the daily limits and the send gate.
- Harvey does not yet write its own opt-outs, sends or replies into the CRM.
