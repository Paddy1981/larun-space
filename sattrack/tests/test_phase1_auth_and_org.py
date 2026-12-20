"""Phase 1 unit tests for SatTrack multi-tenant auth, RBAC, API keys & billing webhooks."""
from __future__ import annotations

import hashlib
import hmac
import os
import sys
import time

import jwt as pyjwt
import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.auth import TenantContext, _verify_token, hash_api_key, require_role
from api.routes_billing import verify_razorpay_signature, verify_stripe_signature


def _make_tinai_jwt(secret: str, exp_offset: int = 3600, role: str = "admin") -> str:
    now = int(time.time())
    payload = {
        "sub": "user-123",
        "email": "ops@example.com",
        "role": role,
        "tenant_id": "org-abc",
        "mfa_verified": True,
        "iat": now,
        "exp": now + exp_offset,
    }
    return pyjwt.encode(payload, secret, algorithm="HS256")


def test_verify_tinai_jwt_valid_expired_tampered(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "unit-test-tinai-secret-value-123456"
    monkeypatch.setenv("TINAI_AUTH_JWT_SECRET", secret)
    monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)

    good = _make_tinai_jwt(secret)
    claims = _verify_token(f"Bearer {good}")
    assert claims["sub"] == "user-123"
    assert claims["tenant_id"] == "org-abc"
    assert claims["mfa_verified"] is True

    expired = _make_tinai_jwt(secret, exp_offset=-60)
    with pytest.raises(HTTPException) as exc_exp:
        _verify_token(f"Bearer {expired}")
    assert exc_exp.value.status_code == 401

    tampered = _make_tinai_jwt("wrong-secret-value-987654")
    with pytest.raises(HTTPException) as exc_bad:
        _verify_token(f"Bearer {tampered}")
    assert exc_bad.value.status_code == 401

    with pytest.raises(HTTPException) as exc_none:
        _verify_token(None)
    assert exc_none.value.status_code == 401


def test_require_role_enforces_rbac() -> None:
    guard = require_role({"admin"})
    admin_ctx = TenantContext(
        user_id="u1",
        email="a@example.com",
        org_id="org-1",
        role="admin",
        plan_tier="pro",
        auth_method="jwt",
    )
    assert guard(admin_ctx) == admin_ctx

    ro_ctx = TenantContext(
        user_id="u2",
        email="m@example.com",
        org_id="org-1",
        role="management",
        plan_tier="pro",
        auth_method="jwt",
    )
    with pytest.raises(HTTPException) as exc:
        guard(ro_ctx)
    assert exc.value.status_code == 403


def test_hash_api_key_deterministic() -> None:
    raw = "stk_live_example_key_value"
    h1 = hash_api_key(raw)
    h2 = hash_api_key(raw)
    assert h1 == h2
    assert len(h1) == 64
    assert h1 != raw


def test_stripe_webhook_signature() -> None:
    secret = "whsec_test_stripe"
    payload = b'{"type":"customer.subscription.updated"}'
    ts = "1700000000"
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()

    assert verify_stripe_signature(payload, f"t={ts},v1={sig}", secret) is True
    assert verify_stripe_signature(payload + b"x", f"t={ts},v1={sig}", secret) is False
    assert verify_stripe_signature(payload, "t=123,v1=deadbeef", secret) is False


def test_razorpay_webhook_signature() -> None:
    secret = "rzp_test_secret"
    payload = b'{"event":"subscription.activated"}'
    sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

    assert verify_razorpay_signature(payload, sig, secret) is True
    assert verify_razorpay_signature(payload + b"!", sig, secret) is False
    assert verify_razorpay_signature(payload, "", secret) is False
