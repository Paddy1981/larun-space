"""
SatTrack — Billing Webhooks (Stripe & Razorpay)

Cryptographically verifies HMAC-SHA256 webhook signatures before modifying
organizations.plan_tier inside a privileged billing transaction.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os

from fastapi import APIRouter, Header, HTTPException, Request

from api.auth import tenant_tx

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/billing", tags=["Billing"])

TIER_MODULES = {
    "free": ["link", "coverage", "orbit"],
    "pro": ["link", "coverage", "orbit", "dashboard"],
    "enterprise": ["link", "coverage", "orbit", "dashboard", "guard", "cap", "safe"],
}


def verify_stripe_signature(payload: bytes, sig_header: str, secret: str) -> bool:
    """Verify Stripe-Signature header (`t=...,v1=...`) using HMAC-SHA256."""
    if not sig_header or not secret:
        return False
    parts = dict(item.split("=", 1) for item in sig_header.split(",") if "=" in item)
    timestamp = parts.get("t", "").strip()
    signature = parts.get("v1", "").strip()
    if not timestamp or not signature:
        return False
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_razorpay_signature(payload: bytes, sig_header: str, secret: str) -> bool:
    """Verify X-Razorpay-Signature header using HMAC-SHA256 hex digest."""
    if not sig_header or not secret:
        return False
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig_header.strip())


def _apply_plan_update(org_id: str, new_tier: str, provider: str, event_type: str, customer_id: str | None = None) -> None:
    if new_tier not in TIER_MODULES:
        raise ValueError(f"Unsupported plan tier: {new_tier}")
    with tenant_tx(org_id, "admin", is_billing=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.organizations
                SET plan_tier = %s::public.plan_tier,
                    enabled_modules = %s,
                    billing_customer_id = COALESCE(%s, billing_customer_id)
                WHERE id = %s
                """,
                (new_tier, TIER_MODULES[new_tier], customer_id, org_id),
            )
            cur.execute(
                """
                INSERT INTO public.audit_logs (org_id, action, module, detail)
                VALUES (%s, %s, 'billing', %s::jsonb)
                """,
                (
                    org_id,
                    f"billing_{provider}_{event_type}",
                    json.dumps({"plan_tier": new_tier, "provider": provider}),
                ),
            )


@router.post("/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
) -> dict:
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Stripe webhook secret not configured")
    raw = await request.body()
    if not verify_stripe_signature(raw, stripe_signature or "", secret):
        raise HTTPException(status_code=401, detail="Invalid Stripe signature")

    event = json.loads(raw.decode("utf-8"))
    event_type = str(event.get("type", ""))
    obj = event.get("data", {}).get("object", {})
    metadata = obj.get("metadata") or {}
    org_id = metadata.get("org_id")
    if not org_id:
        return {"received": True, "ignored": "missing org_id metadata"}

    status = str(obj.get("status", ""))
    requested_tier = str(metadata.get("plan_tier", "pro"))
    if requested_tier not in ("pro", "enterprise"):
        requested_tier = "pro"

    if event_type in ("customer.subscription.deleted", "invoice.payment_failed") or status in ("canceled", "unpaid", "past_due"):
        new_tier = "free"
    elif status in ("active", "trialing") or event_type == "checkout.session.completed":
        new_tier = requested_tier
    else:
        return {"received": True, "ignored": event_type}

    _apply_plan_update(org_id, new_tier, "stripe", event_type, obj.get("customer"))
    return {"received": True, "org_id": org_id, "plan_tier": new_tier}


@router.post("/webhooks/razorpay")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
) -> dict:
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Razorpay webhook secret not configured")
    raw = await request.body()
    if not verify_razorpay_signature(raw, x_razorpay_signature or "", secret):
        raise HTTPException(status_code=401, detail="Invalid Razorpay signature")

    event = json.loads(raw.decode("utf-8"))
    event_type = str(event.get("event", ""))
    entity = event.get("payload", {}).get("subscription", {}).get("entity", {})
    notes = entity.get("notes") or {}
    org_id = notes.get("org_id")
    if not org_id:
        return {"received": True, "ignored": "missing org_id notes"}

    requested_tier = str(notes.get("plan_tier", "pro"))
    if requested_tier not in ("pro", "enterprise"):
        requested_tier = "pro"

    if event_type in ("subscription.cancelled", "subscription.halted", "subscription.paused"):
        new_tier = "free"
    elif event_type in ("subscription.activated", "subscription.charged"):
        new_tier = requested_tier
    else:
        return {"received": True, "ignored": event_type}

    _apply_plan_update(org_id, new_tier, "razorpay", event_type, entity.get("customer_id"))
    return {"received": True, "org_id": org_id, "plan_tier": new_tier}
