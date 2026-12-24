"""Razorpay payment links.

rzp_test_ keys create real test-mode links. With no keys, links are mocked
locally. rzp_live_ keys are refused.
"""
from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from typing import Any

import httpx

from .config import Settings
from .models import Customer

API = "https://api.razorpay.com/v1"


class RazorpayError(Exception):
    """Razorpay said no. Nothing was created."""


class RazorpayUnclear(RazorpayError):
    """No usable answer (timeout, dropped connection, 5xx). The link may or may not exist."""


class DuplicateReference(RazorpayError):
    """Razorpay already has a link with this reference_id."""


def new_client() -> httpx.Client:
    return httpx.Client(timeout=8.0)


def _call(method: str, path: str, s: Settings, client: httpx.Client | None = None, **kwargs: Any) -> dict[str, Any]:
    own_client = client is None
    client = client or new_client()
    try:
        r = client.request(method, f"{API}{path}", auth=(s.razorpay_key_id, s.razorpay_key_secret), **kwargs)
        if r.status_code >= 500:
            raise RazorpayUnclear(f"Razorpay error {r.status_code}")
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise RazorpayUnclear(f"No usable answer from Razorpay: {type(e).__name__}") from e
    finally:
        if own_client:
            client.close()
    if r.status_code >= 400:
        desc = str((body.get("error") or {}).get("description", body))
        low = desc.lower()
        # Their docs show two wordings: "...with reference ID already attempted" and "...reference_id: X already exists".
        duplicate = "already" in low and ("reference id" in low or "reference_id" in low)
        raise (DuplicateReference if duplicate else RazorpayError)(f"Razorpay error {r.status_code}: {desc}")
    return body


def reference_id_for(customer: Customer) -> str:
    """Same failed payment, same reference, so a repeated tool call can't create a second link."""
    return f"{customer.customer_id}-{customer.failed_at}"[:40]


def build_payload(customer: Customer, merchant_name: str, s: Settings) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "amount": customer.amount_due_inr * 100,  # paise
        "currency": "INR",
        "accept_partial": False,
        "description": f"{merchant_name}: {customer.plan_name} (failed autopay on {customer.failed_at})",
        "customer": {"name": customer.name, "email": customer.email},
        "notify": {"sms": s.razorpay_notify_sms, "email": False},
        "reminder_enable": False,
        "reference_id": reference_id_for(customer),
        "expire_by": int(time.time()) + 3 * 24 * 3600,
        "notes": {
            "customer_id": customer.customer_id,
            "failure_reason": customer.failure_reason,
            "source": "autopay-recovery-voice-agent",
        },
    }
    # Only the demo number is ever sent to Razorpay, never the fictional ones.
    if s.demo_phone_number:
        payload["customer"]["contact"] = s.demo_phone_number
    return payload


def create_payment_link(customer: Customer, merchant_name: str, s: Settings, client: httpx.Client | None = None) -> tuple[dict[str, Any], str]:
    mode = s.razorpay_mode
    if mode == "refused_live":
        raise RazorpayError("Live Razorpay keys detected. This project only runs with test keys (rzp_test_...).")
    payload = build_payload(customer, merchant_name, s)

    if mode == "mock":
        link_id = f"plink_mock_{uuid.uuid4().hex[:12]}"
        return ({
            "id": link_id,
            "short_url": f"{s.public_base_url}/mock/pay/{link_id}",
            "amount": payload["amount"],
            "reference_id": payload["reference_id"],
            "status": "created",
        }, mode)

    return _call("POST", "/payment_links", s, client, json=payload), mode


def find_link_by_reference(reference_id: str, s: Settings) -> dict[str, Any] | None:
    """Ask Razorpay whether it already has a link for this failed payment."""
    body = _call("GET", "/payment_links", s, params={"reference_id": reference_id})
    return next((l for l in body.get("payment_links") or [] if l.get("reference_id") == reference_id), None)


def fetch_payment_link(link_id: str, s: Settings) -> dict[str, Any]:
    return _call("GET", f"/payment_links/{link_id}", s)


def verify_webhook_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    """HMAC-SHA256 of the raw body with the webhook secret, as Razorpay signs it."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
