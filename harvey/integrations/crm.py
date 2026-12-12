"""Optional check against the company's own CRM before an email leaves.

Off by default (``compliance.crm.enabled``). When on, Harvey asks the CRM
whether the person or their company has opted out, for the legal entity the
CRM campaign sends as, and sends only on a clear "not blocked":

- the CRM says blocked: the email is cancelled;
- the CRM cannot answer (down, an error, an unreadable reply, a refused
  campaign), or a setting is missing: the email is held and asked about again
  on a later cycle. Unknown is never permission.

Two calls, both read-only: ``GET /crm/api/campaigns/<id>/send-identity`` for
the entity (remembered once it answers) and ``GET /crm/api/suppression/check``
for the address and its domain. The key is this app's own CRM key, read from
the environment (``CRM_APP_TOKEN``); it never appears in a message or a log.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

# Stored on the outbox item, so the dashboard and `harvey outbox` show why.
CRM_OPTED_OUT = "CRM: this person or their company opted out"
CRM_HOLD_PREFIX = "CRM check not made, waiting: "
CRM_INSTANTLY_REFUSED = (
    "Instantly is not used while the CRM check is on: Instantly sends on its own "
    "schedule, so Harvey could not ask the CRM before each email. Use a native "
    "mail provider (gmail, microsoft or smtp)."
)


# A claim the CRM refused for now: the step stays planned, so the email waits.
CRM_WAIT_REASONS = frozenset({
    "not_due", "limit_spacing", "campaign_not_active", "run_not_active",
    "channel_disabled", "identity_refused", "approval_required",
})


@dataclass(frozen=True)
class CrmClaim:
    """The CRM's answer to "may this planned email go now?"."""
    ok: bool = False       # a clear yes: send, then report with claim_id
    claim_id: str = ""
    email: str = ""        # the address the CRM holds for the step's person
    cancel: bool = False   # the step will never be sent: cancel the email
    reason: str = ""       # why not, in plain words; never the key
    due_at: str = ""       # with reason not_due: when the CRM allows it
    status: str = ""       # with a conflict: the step's status in the CRM


@dataclass(frozen=True)
class CrmVerdict:
    allowed: bool      # a clear "not blocked" from the CRM
    blocked: bool      # the CRM says this person or company opted out
    reason: str = ""   # why it is not allowed, in plain words; never the key


class CrmClient:
    def __init__(self, base_url: str, token: str, campaign_id: str,
                 timeout: float = 5.0, transport: httpx.AsyncBaseTransport | None = None,
                 approver: str = "", send_planned_steps: bool = False):
        self.approver = (approver or "").strip()
        self.send_planned_steps = send_planned_steps is True
        self.base_url = (base_url or "").strip().rstrip("/")
        self._token = (token or "").strip()
        self.campaign_id = (campaign_id or "").strip()
        self.timeout = timeout
        self._transport = transport
        self._entity_id = ""

    @classmethod
    def from_config(cls, config, env) -> "CrmClient | None":
        """Build a client when the check is switched on, else return None."""
        settings = getattr(getattr(config, "compliance", None), "crm", None)
        if settings is None or getattr(settings, "enabled", False) is not True:
            return None
        return cls(
            base_url=getattr(settings, "base_url", ""),
            token=getattr(env, "crm_app_token", ""),
            campaign_id=getattr(settings, "campaign_id", ""),
            approver=getattr(settings, "approver", ""),
            send_planned_steps=getattr(settings, "send_planned_steps", False),
        )

    def problem(self) -> str:
        """What is missing or wrong in the settings, or '' when they are usable."""
        if not self.base_url:
            return "compliance.crm.base_url is not set"
        parsed = urlparse(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return "compliance.crm.base_url must start with http:// or https://"
        if not self.campaign_id:
            return "compliance.crm.campaign_id is not set"
        if not self._token:
            return "CRM_APP_TOKEN is not set"
        return ""

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict | None = None):
        try:
            r = await client.get(self.base_url + "/crm/api" + path, params=params,
                                 headers={"Authorization": "Bearer " + self._token})
        except httpx.HTTPError as e:
            return None, f"the CRM could not be reached ({type(e).__name__})"
        if r.status_code != 200:
            return None, f"the CRM answered {r.status_code}"
        try:
            body = r.json()
        except ValueError:
            return None, "the CRM's answer could not be read"
        if not isinstance(body, dict):
            return None, "the CRM's answer could not be read"
        return body, ""

    async def check(self, email: str) -> CrmVerdict:
        """May this address be emailed? Only a clear answer allows it."""
        problem = self.problem()
        if problem:
            return CrmVerdict(False, False, problem)
        address = (email or "").strip().lower()
        if "@" not in address:
            return CrmVerdict(False, False, "no address to check")
        domain = address.rsplit("@", 1)[1]
        async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
            if not self._entity_id:
                identity, why = await self._get(client, f"/campaigns/{self.campaign_id}/send-identity")
                if identity is None:
                    return CrmVerdict(False, False, why)
                entity = identity.get("entity_id")
                if not isinstance(entity, str) or not entity:
                    return CrmVerdict(False, False, "the CRM named no sending entity for the campaign")
                self._entity_id = entity
            answer, why = await self._get(client, "/suppression/check",
                                          {"entity_id": self._entity_id, "email": address, "domain": domain})
        if answer is None:
            return CrmVerdict(False, False, why)
        if answer.get("blocked") is False:
            return CrmVerdict(True, False)
        if answer.get("blocked") is True:
            return CrmVerdict(False, True, CRM_OPTED_OUT)
        return CrmVerdict(False, False, "the CRM's answer could not be read")

    # --- planned steps: Harvey as the email channel of a CRM campaign ---------

    async def _call(self, method: str, path: str, *, params: dict | None = None,
                    body: dict | None = None):
        """(status, json body or None). Status 0 when the CRM could not be reached."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
                r = await client.request(
                    method, self.base_url + "/crm/api" + path, params=params,
                    json=body if method != "GET" else None,
                    headers={"Authorization": "Bearer " + self._token})
        except httpx.HTTPError:
            return 0, None
        try:
            data = r.json()
        except ValueError:
            data = None
        return r.status_code, data if isinstance(data, dict) else None

    async def email_steps(self) -> list[dict] | None:
        """The campaign's email steps that are planned and not yet sent, or
        None when the CRM gave no clear answer."""
        if self.problem():
            return None
        found: list[dict] = []
        for status in ("approved", "proposed"):
            code, data = await self._call("GET", "/steps", params={
                "campaign_id": self.campaign_id, "channel": "email", "status": status, "limit": "100"})
            steps = data.get("steps") if code == 200 and data else None
            if not isinstance(steps, list):
                return None
            found += [s for s in steps if isinstance(s, dict) and s.get("id")]
        return found

    async def contact(self, contact_id: str) -> dict | None:
        code, data = await self._call("GET", f"/contacts/{contact_id}")
        return data if code == 200 else None

    async def approve_in_app(self, step_id: str) -> bool:
        """Record in the CRM that a person approved this email in Harvey."""
        if not self.approver:
            return False
        code, _ = await self._call("POST", f"/steps/{step_id}/approve-in-app",
                                   body={"approved_by": self.approver})
        return code == 200

    async def claim(self, step_id: str) -> CrmClaim:
        """Ask the CRM, just before the send, whether this step may go now.
        Only a well-formed yes is a yes."""
        problem = self.problem()
        if problem:
            return CrmClaim(reason=problem)
        code, data = await self._call("POST", f"/steps/{step_id}/claim", body={})
        data = data or {}
        if code == 200:
            claim_id = data.get("claim_id")
            contact = data.get("contact") if isinstance(data.get("contact"), dict) else {}
            if isinstance(claim_id, str) and claim_id:
                return CrmClaim(ok=True, claim_id=claim_id,
                                email=str(contact.get("email") or "").strip().lower())
            return CrmClaim(reason="the CRM's answer could not be read")
        if code == 422:
            reason = str(data.get("reason") or "refused")[:60]
            if reason in CRM_WAIT_REASONS:
                return CrmClaim(reason=reason, due_at=str(data.get("due_at") or data.get("earliest_at") or ""))
            return CrmClaim(cancel=True, reason=reason)
        if code == 409:
            status = str(data.get("status") or "")[:20]
            if status == "proposed":
                return CrmClaim(reason="waiting for approval", status=status)
            return CrmClaim(cancel=True, reason=f"the CRM step is {status or 'no longer open'}", status=status)
        if code == 404:
            return CrmClaim(cancel=True, reason="the CRM no longer has this step")
        if code == 0:
            return CrmClaim(reason="the CRM could not be reached")
        return CrmClaim(reason=f"the CRM answered {code}")

    async def report(self, step_id: str, body: dict) -> bool:
        """Tell the CRM what happened to a claimed step. Safe to repeat. True
        when the CRM has it (or says it can never take it, so asking again
        is pointless)."""
        code, _ = await self._call("POST", f"/steps/{step_id}/result", body=body)
        return code in (200, 403, 404, 409)

    async def release(self, step_id: str, claim_id: str, reason: str) -> bool:
        """Nothing was sent; give the step back so it can go later."""
        code, _ = await self._call("POST", f"/steps/{step_id}/release",
                                   body={"claim_id": claim_id, "reason": reason[:200]})
        return code == 200

    async def step(self, step_id: str) -> tuple[int, dict | None]:
        return await self._call("GET", f"/steps/{step_id}")

    async def touch(self, body: dict) -> int:
        """Write one touch. Returns the HTTP status, 0 when unreachable."""
        code, _ = await self._call("POST", "/touches", body=body)
        return code
