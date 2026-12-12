"""Harvey as the email channel of a CRM campaign (compliance.crm).

One CRM step is one email. Harvey reads the email steps planned in the CRM,
writes each email from the step's angle and puts it in the Outbox. Just
before an email leaves, Harvey claims its step from the CRM: the email goes
only on a clear yes. Afterwards Harvey reports what happened, and keeps
reporting until the CRM has it.

The CRM here is a stand-in served through httpx's mock transport: no network,
no real company, example.com addresses only.
"""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from harvey.agents.crm_channel import flush_crm_touches, pull_steps, queue_crm_reply
from harvey.integrations.crm import CrmClient, CRM_HOLD_PREFIX
from tests.test_outbox_native import (  # noqa: F401  (state is a fixture)
    Cfg, Env, FakeProvider, make_handler, make_sender, state,
)

CAMPAIGN = "11111111-2222-4333-8444-555555555555"
ENTITY = "99999999-2222-4333-8444-555555555555"
ACCOUNT = "aaaaaaaa-2222-4333-8444-555555555555"
CONTACT = "cccccccc-2222-4333-8444-555555555555"
STEP = "55555555-2222-4333-8444-555555555555"


def _past():
    return (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()


class FakeCrm:
    """A small stand-in for the CRM's step routes. It keeps each step's state."""

    def __init__(self):
        self.steps = {STEP: self._step(STEP, "approved")}
        self.contacts = {CONTACT: {"id": CONTACT, "account_id": ACCOUNT, "name": "Jane Doe",
                                   "title": "Head of Support", "email": "jane@acme.example",
                                   "email_status": "verified"}}
        self.refuse = ""            # a 422 reason for the next claim
        self.down = False           # every call fails to connect
        self.result_down = False    # only the result call fails
        self.calls = []
        self.results = []
        self.released = []
        self.approved_in_app = []
        self.blocked = set()
        self.touches = []
        self.touch_down = False

    @staticmethod
    def _step(step_id, status, contact_id=CONTACT):
        return {"id": step_id, "campaign_id": CAMPAIGN, "entity_id": ENTITY, "account_id": ACCOUNT,
                "contact_id": contact_id, "channel": "email", "status": status, "due_at": _past(),
                "brief": "They run support by email only; lead with faster first answers.",
                "account": {"id": ACCOUNT, "name": "Acme", "apex": "acme.example"},
                "contact": {"id": contact_id, "name": "Jane Doe", "title": "Head of Support"}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        self.calls.append((method, path))
        if self.down:
            raise httpx.ConnectError("connection refused")
        if path.endswith("/send-identity"):
            return httpx.Response(200, json={"campaign_id": CAMPAIGN, "entity_id": ENTITY})
        if path.endswith("/suppression/check"):
            p = request.url.params
            hit = p.get("email") in self.blocked or p.get("domain") in self.blocked
            return httpx.Response(200, json={"blocked": hit, "hits": []})
        if method == "GET" and path == "/crm/api/steps":
            want = request.url.params.get("status")
            return httpx.Response(200, json={"steps": [s for s in self.steps.values() if s["status"] == want]})
        if method == "POST" and path == "/crm/api/touches":
            if self.touch_down:
                raise httpx.ConnectError("connection refused")
            if body["idempotency_key"] not in [t["idempotency_key"] for t in self.touches]:
                self.touches.append(body)
            return httpx.Response(201, json={"id": "touch-1"})
        if method == "GET" and path.startswith("/crm/api/steps/") and len(path.split("/")) == 5:
            found = self.steps.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"error": "not_found"})
        if method == "GET" and path.startswith("/crm/api/contacts/"):
            c = self.contacts.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=c) if c else httpx.Response(404, json={"error": "not_found"})
        parts = path.split("/")
        step = self.steps.get(parts[4]) if len(parts) > 5 and parts[3] == "steps" else None
        if step is None:
            return httpx.Response(404, json={"error": "not_found"})
        action = parts[5]
        if action == "approve-in-app":
            if step["status"] != "proposed":
                return httpx.Response(409, json={"error": "conflict", "status": step["status"]})
            step["status"] = "approved"
            self.approved_in_app.append(body.get("approved_by"))
            return httpx.Response(200, json={"step": step})
        if action == "claim":
            if step["status"] == "claimed" and step.get("claim_id"):
                pass  # the same caller again: the same claim
            elif step["status"] != "approved":
                return httpx.Response(409, json={"error": "conflict", "status": step["status"]})
            elif self.refuse:
                reason, self.refuse = self.refuse, ""
                if reason == "suppressed":
                    step["status"] = "cancelled"
                extra = {"due_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()} \
                    if reason == "not_due" else {}
                return httpx.Response(422, json={"error": "refused", "reason": reason, **extra})
            step["status"], step["claim_id"] = "claimed", "claim-1"
            return httpx.Response(200, json={
                "claim_id": "claim-1", "step": step, "contact": self.contacts[step["contact_id"]],
                "account": step["account"], "brief": step["brief"]})
        if action == "release":
            step["status"] = "approved"
            step.pop("claim_id", None)
            self.released.append(body)
            return httpx.Response(200, json={"step": step})
        if action == "result":
            if self.result_down:
                raise httpx.ConnectError("connection refused")
            if body.get("claim_id") != step.get("claim_id"):
                return httpx.Response(409, json={"error": "conflict", "reason": "claim_mismatch"})
            step["status"] = "done" if body["outcome"] == "done" else "failed"
            if body not in self.results:
                self.results.append(body)
            return httpx.Response(200, json={"step": step, "touch": None})
        return httpx.Response(404, json={"error": "not_found"})


def client(fake):
    return CrmClient(base_url="http://crm.test", token="app-key", campaign_id=CAMPAIGN,
                     approver="asha", transport=httpx.MockTransport(fake.handler))


class Drafts:
    """Stands in for the writer: records the angle it was given."""

    def __init__(self, ok=True):
        self.ok = ok
        self.angles = []

    async def __call__(self, prospect, angle=""):
        self.angles.append(angle)
        if not self.ok:
            return None
        return {"subject": "faster first answers", "body": "Hi Jane, a short note about support. Worth a look?"}


async def _staged(state, fake, approve="you"):
    """Pull the step into the Outbox and approve it the way a person would."""
    crm = client(fake)
    assert await pull_steps(state, crm, Drafts()) == 1
    item = (await state.get_outbox(status="pending_review"))[0]
    if approve == "you":
        await state.approve_outbox(item["id"])
    elif approve:
        async with state._connect() as db:
            await db.execute("UPDATE outbox SET status = 'approved', approved_by = ? WHERE id = ?",
                             (approve, item["id"]))
            await db.commit()
    sender = make_sender(state, FakeProvider(), require_approval=(approve == "you"))
    sender.crm = crm
    return sender, sender.provider, item["id"]


# --- reading the plan into the Outbox ---------------------------------------

@pytest.mark.asyncio
async def test_a_planned_email_step_becomes_one_outbox_email_written_from_its_angle(state):
    fake, drafts = FakeCrm(), Drafts()
    assert await pull_steps(state, client(fake), drafts) == 1
    items = await state.get_outbox()
    assert len(items) == 1
    item = items[0]
    assert (item["to_email"], item["status"], item["kind"]) == ("jane@acme.example", "pending_review", "sequence")
    assert item["crm_step_id"] == STEP and item["campaign_id"] == "crm:" + CAMPAIGN
    assert drafts.angles == ["They run support by email only; lead with faster first answers."]
    prospect = await state.get_prospect(item["prospect_id"])
    assert (prospect.first_name, prospect.company, prospect.email_status) == ("Jane", "Acme", "verified")


@pytest.mark.asyncio
async def test_reading_the_plan_again_adds_nothing(state):
    fake = FakeCrm()
    crm = client(fake)
    await pull_steps(state, crm, Drafts())
    assert await pull_steps(state, crm, Drafts()) == 0
    assert len(await state.get_outbox()) == 1


@pytest.mark.asyncio
async def test_a_step_still_waiting_for_approval_is_read_too(state):
    fake = FakeCrm()
    fake.steps[STEP]["status"] = "proposed"
    assert await pull_steps(state, client(fake), Drafts()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["no_draft", "no_address", "crm_down"])
async def test_nothing_is_queued_when_the_email_cannot_be_prepared(state, problem):
    fake = FakeCrm()
    drafts = Drafts(ok=problem != "no_draft")
    if problem == "no_address":
        fake.contacts[CONTACT]["email"] = None
    if problem == "crm_down":
        fake.down = True
    assert await pull_steps(state, client(fake), drafts) == 0
    assert await state.get_outbox() == []


# --- the claim before the send ----------------------------------------------

@pytest.mark.asyncio
async def test_the_email_leaves_once_after_a_claim_and_the_result_is_reported(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake)
    await sender._run_native()
    assert [m["to"] for m in provider.sent] == ["jane@acme.example"]
    order = [p.rsplit("/", 1)[1] for _m, p in fake.calls if "/steps/" in p]
    assert order == ["claim", "result"]
    result = fake.results[0]
    assert result["outcome"] == "done" and result["touch"]["kind"] == "harvey_email"
    assert result["touch"]["detail"]["message_id"] == "<m1@x>"
    assert "body" not in json.dumps(result) and "Hi Jane" not in json.dumps(result)
    item = await state.get_outbox_item(item_id)
    assert (item["status"], item["crm_report"]) == ("sent", "done")
    await sender._run_native()
    assert len(provider.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,status", [
    ("suppressed", "cancelled"), ("limit_touches", "cancelled"), ("run_expired", "cancelled"),
    ("not_due", "approved"), ("limit_spacing", "approved"), ("channel_disabled", "approved"),
    ("campaign_not_active", "approved"),
])
async def test_a_refused_claim_sends_nothing(state, reason, status):
    fake = FakeCrm()
    fake.refuse = reason
    sender, provider, item_id = await _staged(state, fake)
    await sender._run_native()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == status
    assert reason in (item["error"] or "")


@pytest.mark.asyncio
async def test_a_crm_that_cannot_be_reached_holds_the_email(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake)
    fake.down = True
    await sender._run_native()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "approved" and (item["error"] or "").startswith(CRM_HOLD_PREFIX)
    fake.down = False
    await sender._run_native()
    assert len(provider.sent) == 1


@pytest.mark.asyncio
async def test_with_the_crm_setting_off_a_planned_email_never_leaves(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake)
    sender.crm = None
    await sender._run_native()
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_a_step_already_finished_or_cancelled_in_the_crm_cancels_the_email(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake)
    fake.steps[STEP]["status"] = "cancelled"
    await sender._run_native()
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_changed_recipient_in_the_crm_cancels_the_email_and_says_so(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake)
    fake.contacts[CONTACT]["email"] = "someone.else@acme.example"
    await sender._run_native()
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "cancelled"
    assert fake.results and fake.results[0]["outcome"] == "failed"


# --- approval (decision D14: the person approves where the real email shows) --

@pytest.mark.asyncio
async def test_a_persons_approval_in_harvey_is_recorded_in_the_crm_before_the_claim(state):
    fake = FakeCrm()
    fake.steps[STEP]["status"] = "proposed"
    sender, provider, _ = await _staged(state, fake, approve="you")
    await sender._run_native()
    assert fake.approved_in_app == ["asha"]
    assert len(provider.sent) == 1


@pytest.mark.asyncio
async def test_autopilot_cannot_approve_a_step_the_crm_wants_a_person_to_approve(state):
    fake = FakeCrm()
    fake.steps[STEP]["status"] = "proposed"
    sender, provider, item_id = await _staged(state, fake, approve="autopilot")
    await sender._run_native()
    assert provider.sent == [] and fake.approved_in_app == []
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


# --- the report afterwards ----------------------------------------------------

@pytest.mark.asyncio
async def test_a_report_that_did_not_arrive_is_sent_again_and_the_email_is_not(state):
    fake = FakeCrm()
    fake.result_down = True
    sender, provider, item_id = await _staged(state, fake)
    await sender._run_native()
    assert len(provider.sent) == 1 and fake.results == []
    assert (await state.get_outbox_item(item_id))["crm_report"].startswith("due")
    fake.result_down = False
    await sender._run_native()
    assert len(provider.sent) == 1
    assert [r["outcome"] for r in fake.results] == ["done"]
    assert (await state.get_outbox_item(item_id))["crm_report"] == "done"


@pytest.mark.asyncio
async def test_a_send_the_mail_provider_refused_is_reported_as_failed(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake)
    provider.fail_next = True
    await sender._run_native()
    assert provider.sent == []
    assert [r["outcome"] for r in fake.results] == ["failed"]
    assert (await state.get_outbox_item(item_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_an_email_rejected_in_harvey_closes_its_step_in_the_crm(state):
    fake = FakeCrm()
    sender, provider, item_id = await _staged(state, fake, approve="")
    await state.update_outbox_item(item_id, status="rejected")
    await sender._run_native()
    assert provider.sent == []
    assert [r["outcome"] for r in fake.results] == ["failed"]
    assert fake.results[0]["fail_reason"] == "harvey_rejected"
    assert fake.steps[STEP]["status"] == "failed"
    await sender._run_native()
    assert len(fake.results) == 1


# --- a reply to a planned email reaches the CRM -------------------------------

async def _sent(state, fake):
    sender, provider, item_id = await _staged(state, fake)
    await sender._run_native()
    assert len(provider.sent) == 1
    item = await state.get_outbox_item(item_id)
    return sender, await state.get_prospect(item["prospect_id"])


@pytest.mark.asyncio
async def test_a_reply_is_reported_once_as_a_reply_touch_without_its_text(state):
    fake = FakeCrm()
    sender, prospect = await _sent(state, fake)
    assert await queue_crm_reply(state, prospect, "interested", "reply-1") is True
    assert await queue_crm_reply(state, prospect, "interested", "reply-1") is False
    await flush_crm_touches(state, sender.crm)
    await flush_crm_touches(state, sender.crm)
    assert len(fake.touches) == 1
    touch = fake.touches[0]
    assert (touch["kind"], touch["account_id"], touch["contact_id"]) == ("reply", ACCOUNT, CONTACT)
    assert (touch["entity_id"], touch["campaign_id"]) == (ENTITY, CAMPAIGN)
    assert touch["detail"] == {"channel": "email", "source": "harvey", "step_id": STEP}
    assert touch["idempotency_key"] == "harvey-reply:reply-1"


@pytest.mark.asyncio
async def test_an_unsubscribe_is_reported_as_an_opt_out(state):
    fake = FakeCrm()
    sender, prospect = await _sent(state, fake)
    await queue_crm_reply(state, prospect, "unsubscribe", "reply-2")
    await flush_crm_touches(state, sender.crm)
    assert fake.touches[0]["detail"]["opt_out"] is True


@pytest.mark.asyncio
async def test_an_out_of_office_note_is_not_a_reply_from_a_person(state):
    fake = FakeCrm()
    _sender, prospect = await _sent(state, fake)
    assert await queue_crm_reply(state, prospect, "ooo", "reply-3") is False


@pytest.mark.asyncio
async def test_a_reply_from_someone_with_no_planned_email_is_not_reported(state):
    from tests.test_outbox_native import seed_prospect
    prospect = await state.get_prospect(await seed_prospect(state, email="sam@other.example"))
    assert await queue_crm_reply(state, prospect, "interested", "reply-4") is False


@pytest.mark.asyncio
async def test_a_reply_report_waits_while_the_crm_is_down_and_arrives_later(state):
    fake = FakeCrm()
    sender, prospect = await _sent(state, fake)
    fake.touch_down = True
    await queue_crm_reply(state, prospect, "question", "reply-5")
    await flush_crm_touches(state, sender.crm)
    assert fake.touches == []
    fake.touch_down = False
    await flush_crm_touches(state, sender.crm)
    assert len(fake.touches) == 1


@pytest.mark.asyncio
async def test_the_reply_handler_queues_the_report(state):
    fake = FakeCrm()
    sender, prospect = await _sent(state, fake)
    handler = make_handler(state, FakeProvider(), intent="interested")
    handler.crm = sender.crm
    await handler._process_reply("jane@acme.example", "Sounds useful, tell me more.", "reply-6")
    assert [t["idempotency_key"] for t in fake.touches] == ["harvey-reply:reply-6"]
    assert "Sounds useful" not in json.dumps(fake.touches)
