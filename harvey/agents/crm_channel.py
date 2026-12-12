"""Harvey as the email channel of a CRM campaign (compliance.crm).

The CRM plans; Harvey writes and sends. One CRM step is one email:

1. ``pull_steps`` reads the campaign's planned email steps, writes each email
   from the step's angle and queues it in the Outbox for review, tied to its
   step. A step is queued once.
2. Just before such an email leaves, the sender claims the step from the CRM
   (``Sender._crm_claim``). The email goes only on a clear yes.
3. Afterwards the sender reports the result, and keeps a note of any report
   the CRM did not take so it is sent again next cycle.

No message text is sent to the CRM: only that an email went, when, and its
message id.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from harvey.models.prospect import Prospect

logger = logging.getLogger("harvey.crm")

# The Outbox campaign id of emails planned by a CRM campaign.
CRM_CAMPAIGN_PREFIX = "crm:"
MAX_STEPS_PER_PULL = 20
_STATUS = {"verified": "verified", "risky": "risky", "guess": "guess", "bounced": "invalid"}


def _naive_utc(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


async def _prospect_for(state, contact: dict, account: dict) -> Prospect | None:
    email = str(contact.get("email") or "").strip().lower()
    if "@" not in email:
        return None
    found = await state.get_prospect_by_email(email)
    if found is not None:
        return found
    first, _, last = str(contact.get("name") or "").strip().partition(" ")
    status = _STATUS.get(str(contact.get("email_status") or ""), "guess")
    prospect_id = await state.add_prospect(Prospect(
        first_name=first, last_name=last.strip(), title=str(contact.get("title") or ""),
        company=str(account.get("name") or ""), email=email, email_status=status,
        email_verified=(status == "verified"), source="crm",
    ))
    return await state.get_prospect(prospect_id)


async def pull_steps(state, crm, write, provider_name: str = "") -> int:
    """Queue one email for each planned step that has none yet. Returns how
    many were queued. ``write(prospect, angle)`` returns {"subject", "body"}
    or None. Anything unclear queues nothing; the step is looked at again
    next time."""
    steps = await crm.email_steps()
    if steps is None:
        logger.warning("CRM: the planned email steps could not be read; nothing queued.")
        return 0
    queued = 0
    for step in steps[:MAX_STEPS_PER_PULL]:
        step_id = str(step["id"])
        if await state.outbox_has_crm_step(step_id):
            continue
        contact_id = step.get("contact_id")
        contact = await crm.contact(str(contact_id)) if contact_id else None
        if not contact:
            continue
        account = step.get("account") if isinstance(step.get("account"), dict) else {}
        prospect = await _prospect_for(state, contact, account)
        if prospect is None:
            continue
        draft = await write(prospect, str(step.get("brief") or ""))
        if not draft:
            continue
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        due = _naive_utc(step.get("due_at")) or now
        campaign_key = CRM_CAMPAIGN_PREFIX + crm.campaign_id
        item_id = await state.add_outbox_item(
            prospect_id=prospect.id, to_email=prospect.email,
            subject=draft["subject"], body=draft["body"],
            send_at=max(due, now).isoformat(), status="pending_review",
            campaign_id=campaign_key, kind="sequence", provider=provider_name,
            step=await state.next_crm_step_number(campaign_key, prospect.id),
        )
        if not item_id:
            continue
        if not await state.set_outbox_crm_step(item_id, step_id):
            await state.update_outbox_item(item_id, status="cancelled",
                                           error="another email already holds this CRM step")
            continue
        queued += 1
    if queued:
        logger.info(f"CRM: {queued} planned email(s) written and waiting in the Outbox.")
    return queued


# Replies that are not a person answering.
_NOT_A_PERSON = frozenset({"ooo"})


async def queue_crm_reply(state, prospect, intent: str, reply_id: str) -> bool:
    """Note, for the CRM, that this person answered a planned email. Only
    the fact is kept: which step, when, and whether they asked to stop.
    False when there is nothing to report or it is already noted."""
    if intent in _NOT_A_PERSON or not reply_id:
        return False
    step_id = await state.last_sent_crm_step(prospect.id)
    if not step_id:
        return False
    return await state.queue_crm_fact("harvey-reply:" + reply_id, {
        "step_id": step_id, "at": datetime.now(timezone.utc).isoformat(),
        "opt_out": intent == "unsubscribe",
    })


async def flush_crm_touches(state, crm) -> int:
    """Send the queued facts to the CRM. One the CRM cannot be asked about
    stays queued; one it refuses for good is marked and not sent again."""
    import json
    if crm is None or crm.problem():
        return 0
    sent = 0
    for fact in await state.crm_facts_pending():
        try:
            payload = json.loads(fact["payload"])
        except ValueError:
            await state.set_crm_fact_status(fact["id"], "refused")
            continue
        code, step = await crm.step(str(payload.get("step_id")))
        if code == 404:
            await state.set_crm_fact_status(fact["id"], "refused")
            continue
        if code != 200 or not step:
            break  # not answering: the rest wait too
        detail = {"channel": "email", "source": "harvey", "step_id": step.get("id")}
        if payload.get("opt_out"):
            detail["opt_out"] = True
        code = await crm.touch({
            "account_id": step.get("account_id"), "contact_id": step.get("contact_id"),
            "entity_id": step.get("entity_id"), "campaign_id": step.get("campaign_id"),
            "kind": "reply", "at": payload.get("at"), "detail": detail,
            "idempotency_key": fact["idempotency_key"],
        })
        if code in (200, 201):
            await state.set_crm_fact_status(fact["id"], "sent")
            sent += 1
        elif code in (400, 404, 409, 422):
            logger.warning(f"CRM: a reply report was refused ({code}) and will not be sent again.")
            await state.set_crm_fact_status(fact["id"], "refused")
        else:
            break
    return sent
