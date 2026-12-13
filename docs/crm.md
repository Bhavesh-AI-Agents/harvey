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
- For email Harvey plans itself (its own campaigns), Harvey does not write
  sends, replies or opt-outs into the CRM. It does for email the CRM planned,
  below.

## Sending the CRM campaign's planned emails

Off unless `send_planned_steps: true`. With it on, Harvey is the email channel
of the CRM campaign: the CRM decides who gets an email and when, and Harvey
writes and sends it. One CRM step is one email.

1. Each cycle Harvey reads the campaign's planned email steps
   (`GET /crm/api/steps`), writes one email per step from the step's angle,
   and puts it in the Outbox for review. A step is read once.
2. You approve it in the Outbox, where the real email is shown. If the CRM
   was still waiting for a person's approval, Harvey records yours there
   under the name in `approver`. Autopilot's approval is not a person's:
   such a step waits.
3. Just before the email leaves, Harvey claims the step
   (`POST /crm/api/steps/<id>/claim`). The email goes only on a clear yes. A
   refusal for good (the person opted out, a limit is reached, the campaign
   ended) cancels the email; anything else, a CRM that cannot be reached
   included, leaves it waiting for the next cycle.
4. After the send Harvey reports it (`POST /crm/api/steps/<id>/result`) and
   the CRM writes the touch. A report the CRM did not take is kept and sent
   again; the email is never sent twice.
5. When the person answers, Harvey tells the CRM (a `reply` touch), so the
   campaign stops on every channel. An unsubscribe is sent as an opt-out.
   An out-of-office note is not reported.
6. An email that ends in Harvey unsent (you rejected it, a check failed it)
   closes its step in the CRM as failed, so the campaign does not wait on it.

What the CRM receives: that an email went, when, and its message id; that a
reply came, and whether it asked to stop. Never the text of an email or a
reply.

```yaml
compliance:
  crm:
    enabled: true
    base_url: "http://127.0.0.1:8091"
    campaign_id: "<the CRM campaign's id>"
    send_planned_steps: true
    approver: "<your name in the CRM>"
```

An email whose send raised an error part-way may or may not have gone. Harvey
reports nothing for it; the CRM shows the step to a person when its claim
runs out.
