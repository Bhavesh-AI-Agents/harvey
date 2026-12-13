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


@dataclass(frozen=True)
class CrmVerdict:
    allowed: bool      # a clear "not blocked" from the CRM
    blocked: bool      # the CRM says this person or company opted out
    reason: str = ""   # why it is not allowed, in plain words; never the key


class CrmClient:
    def __init__(self, base_url: str, token: str, campaign_id: str,
                 timeout: float = 5.0, transport: httpx.AsyncBaseTransport | None = None):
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
