"""The optional CRM check (compliance.crm): before any email leaves, Harvey asks
the company's CRM whether the person or their company opted out. Only a clear
"not blocked" lets the email go. A hit cancels it; a CRM that cannot answer, or
a missing setting, holds it for a later cycle. Off by default.

The CRM here is a stand-in served through httpx's mock transport: no network,
no real company, example.com addresses only.
"""

import httpx
import pytest

from harvey.integrations.crm import CrmClient, CRM_HOLD_PREFIX, CRM_OPTED_OUT
from tests.test_outbox_native import (  # noqa: F401  (state is a fixture)
    Cfg, Env, FakeProvider, make_sender, seed_campaign, seed_prospect, state,
)

CAMPAIGN = "11111111-2222-4333-8444-555555555555"
ENTITY = "99999999-2222-4333-8444-555555555555"


class FakeCrm:
    """Answers the two routes the client uses, and records what it was asked."""

    def __init__(self):
        self.blocked = set()        # addresses or domains
        self.mode = "ok"            # ok | down | error | garbage | identity_refused | unauthorized
        self.calls = []
        self.tokens = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, dict(request.url.params)))
        self.tokens.add(request.headers.get("authorization"))
        if self.mode == "down":
            raise httpx.ConnectError("connection refused")
        if self.mode == "error":
            return httpx.Response(500, json={"error": "internal"})
        if self.mode == "unauthorized":
            return httpx.Response(401, json={"error": "unauthorized"})
        if request.url.path.endswith("/send-identity"):
            if self.mode == "identity_refused":
                return httpx.Response(422, json={"error": "refused", "reason": "sender_email_empty"})
            return httpx.Response(200, json={"campaign_id": CAMPAIGN, "entity_id": ENTITY})
        if request.url.path.endswith("/suppression/check"):
            if self.mode == "garbage":
                return httpx.Response(200, text="<html>")
            p = request.url.params
            hit = p.get("email") in self.blocked or p.get("domain") in self.blocked
            return httpx.Response(200, json={"blocked": hit, "hits": []})
        return httpx.Response(404, json={"error": "not_found"})


def client(fake, **kw):
    args = {"base_url": "http://crm.test", "token": "app-key", "campaign_id": CAMPAIGN}
    args.update(kw)
    return CrmClient(transport=httpx.MockTransport(fake.handler), **args)


# --- the client -----------------------------------------------------------

@pytest.mark.asyncio
async def test_a_clear_answer_allows_and_asks_for_the_campaigns_entity():
    fake = FakeCrm()
    v = await client(fake).check("jane@acme.example")
    assert (v.allowed, v.blocked) == (True, False)
    assert fake.calls[0][1] == f"/crm/api/campaigns/{CAMPAIGN}/send-identity"
    assert fake.calls[1][2] == {"entity_id": ENTITY, "email": "jane@acme.example", "domain": "acme.example"}
    assert fake.tokens == {"Bearer app-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["jane@acme.example", "acme.example"])
async def test_an_opt_out_of_the_person_or_the_company_blocks(blocked):
    fake = FakeCrm()
    fake.blocked.add(blocked)
    v = await client(fake).check("Jane@Acme.example")
    assert (v.allowed, v.blocked) == (False, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["down", "error", "garbage", "identity_refused", "unauthorized"])
async def test_anything_but_a_clear_answer_fails_closed_and_is_not_a_block(mode):
    fake = FakeCrm()
    fake.mode = mode
    v = await client(fake).check("jane@acme.example")
    assert (v.allowed, v.blocked) == (False, False)
    assert v.reason
    assert "app-key" not in v.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [{"base_url": ""}, {"token": ""}, {"campaign_id": ""}, {"base_url": "crm.test"}])
async def test_a_missing_or_bad_setting_fails_closed_without_calling_anything(missing):
    fake = FakeCrm()
    c = client(fake, **missing)
    assert c.problem()
    v = await c.check("jane@acme.example")
    assert (v.allowed, v.blocked) == (False, False)
    assert fake.calls == []


@pytest.mark.asyncio
async def test_the_entity_is_asked_once_and_the_opt_out_check_every_time():
    fake = FakeCrm()
    c = client(fake)
    await c.check("a@acme.example")
    await c.check("b@acme.example")
    paths = [p for _m, p, _q in fake.calls]
    assert paths.count(f"/crm/api/campaigns/{CAMPAIGN}/send-identity") == 1
    assert paths.count("/crm/api/suppression/check") == 2


def test_the_check_is_off_unless_switched_on():
    assert CrmClient.from_config(Cfg(), Env()) is None

    class On(Cfg):
        class compliance:
            class crm:
                enabled = True
                base_url = "http://crm.test"
                campaign_id = CAMPAIGN

    class EnvOn(Env):
        crm_app_token = "app-key"

    c = CrmClient.from_config(On(), EnvOn())
    assert c is not None and c.problem() == ""
    # Switched on with nothing filled in: a client that holds everything.
    class Empty(Cfg):
        class compliance:
            class crm:
                enabled = True
                base_url = ""
                campaign_id = ""
    assert CrmClient.from_config(Empty(), Env()).problem()


# --- inside the send loop ---------------------------------------------------

async def _sender(state, fake, **kw):
    pid = await seed_prospect(state, email="jane@acme.example")
    await seed_campaign(state, [pid])
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)
    sender.crm = client(fake, **kw)
    return sender, provider, pid


@pytest.mark.asyncio
async def test_a_clear_crm_answer_sends_as_before(state):
    fake = FakeCrm()
    sender, provider, _ = await _sender(state, fake)
    await sender._run_native()
    assert [m["to"] for m in provider.sent] == ["jane@acme.example"]
    assert any(p == "/crm/api/suppression/check" for _m, p, _q in fake.calls)


@pytest.mark.asyncio
async def test_a_crm_opt_out_cancels_the_email_and_nothing_is_sent(state):
    fake = FakeCrm()
    fake.blocked.add("jane@acme.example")
    sender, provider, _ = await _sender(state, fake)
    await sender._run_native()
    assert provider.sent == []
    cancelled = await state.get_outbox(status="cancelled")
    assert cancelled and all(CRM_OPTED_OUT in (i.get("error") or "") for i in cancelled if i["step"] == 1)
    assert await state.get_outbox(status="sent") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["down", "error", "garbage", "unauthorized"])
async def test_a_crm_that_cannot_answer_holds_the_email_for_a_later_cycle(state, mode):
    fake = FakeCrm()
    fake.mode = mode
    sender, provider, _ = await _sender(state, fake)
    await sender._run_native()
    assert provider.sent == []
    held = [i for i in await state.get_outbox(status="approved") if i["step"] == 1]
    assert len(held) == 1 and (held[0].get("error") or "").startswith(CRM_HOLD_PREFIX)
    # The CRM answers again: the same email goes on the next cycle.
    fake.mode = "ok"
    await sender._drain_due()
    assert [m["to"] for m in provider.sent] == ["jane@acme.example"]


@pytest.mark.asyncio
async def test_switched_on_with_a_missing_setting_nothing_goes_out(state):
    fake = FakeCrm()
    sender, provider, _ = await _sender(state, fake, token="")
    await sender._run_native()
    assert provider.sent == [] and fake.calls == []
    assert await state.get_outbox(status="sent") == []


@pytest.mark.asyncio
async def test_with_the_check_off_harvey_sends_exactly_as_before(state):
    pid = await seed_prospect(state, email="jane@acme.example")
    await seed_campaign(state, [pid])
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)
    assert sender.crm is None
    await sender._run_native()
    assert len(provider.sent) == 1


@pytest.mark.asyncio
async def test_the_instantly_path_is_refused_while_the_crm_check_is_on(state):
    fake = FakeCrm()
    sender, _provider, _ = await _sender(state, fake)
    deployed = []

    class Instantly:
        async def create_campaign(self, *a, **k):
            deployed.append("create")
            return {"id": "x"}

        def __getattr__(self, name):
            async def call(*a, **k):
                deployed.append(name)
                return {}
            return call

    sender.instantly = Instantly()

    class Campaign:
        id = "c1"; name = "n"; sequence = []; instantly_campaign_id = ""

    result = await sender._deploy_campaign(Campaign())
    assert deployed == []
    assert "CRM" in str(result)
