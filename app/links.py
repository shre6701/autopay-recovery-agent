"""Gets the one payment link for a failed payment, however many requests ask for it.

The request is written down before Razorpay is called. If the answer gets lost
on the way back, that note is how we know to go and look for the link.
"""
from __future__ import annotations

import time
from typing import Any

from .config import Settings
from .db import Store
from .models import Customer, FailureReason
from .razorpay_client import (DuplicateReference, RazorpayError, RazorpayUnclear, create_payment_link,
                              find_link_by_reference, reference_id_for)

STALE_AFTER_S = 30.0  # a request still "creating" after this long belonged to a process that died
WAIT_S = 3.0          # how long a second request waits for the first one's link


def blocked_reason(customer: Customer, status: str) -> str | None:
    """Why this customer must not be sent a link or booked for a retry, as an instruction to the agent."""
    if status == "recovered":
        return "This payment has already been received. Thank the customer and do not ask for payment again."
    if customer.dnd or not customer.consent_to_call:
        return "This customer has not agreed to be contacted. Do not send anything. End the call politely."
    if customer.failure_reason == FailureReason.DISPUTED or status == "handed_off":
        return "A person from the team is handling this. Do not ask for payment. Say someone will get back to them."
    if status == "cancelled":
        return "This customer asked to cancel. Do not ask for payment. Say the team will confirm the cancellation."
    return None


def get_or_create_link(store: Store, customer: Customer, merchant: str, s: Settings) -> tuple[dict[str, Any], bool]:
    """Returns (saved link, created_now). Raises RazorpayError if there is no link to give out yet."""
    ref = reference_id_for(customer)
    deadline = time.monotonic() + WAIT_S
    while True:
        saved = store.link_by_reference(ref)
        if saved:
            return saved, False
        claim = store.claim_link_request(ref, customer.customer_id, STALE_AFTER_S)
        if claim != "wait":
            break
        if time.monotonic() > deadline:
            raise RazorpayUnclear("Another request is still creating this link")
        time.sleep(0.05)

    try:
        link = find_link_by_reference(ref, s) if claim == "check" and s.razorpay_mode == "test" else None
        if link is None:
            try:
                link, _ = create_payment_link(customer, merchant, s)
            except (DuplicateReference, RazorpayUnclear) as e:
                # Razorpay has it, or might. Look before giving up.
                link = find_link_by_reference(ref, s)
                if link is None:
                    raise RazorpayUnclear(str(e)) from e
    except RazorpayUnclear:
        store.link_request_unclear(ref)
        raise
    except RazorpayError:
        store.drop_link_request(ref)  # a clear no, so the next request may start fresh
        raise
    except BaseException:
        store.link_request_unclear(ref)
        raise
    created = store.save_link(link, customer.customer_id, s.razorpay_mode)
    result = store.link_by_reference(ref)
    assert result is not None
    return result, created


def recover_lost_links(store: Store, s: Settings) -> list[str]:
    """Looks up every request whose answer never arrived. Creates nothing."""
    found = []
    for req in store.open_link_requests():
        if req["state"] == "creating" and time.time() - req["started_at"] <= STALE_AFTER_S:
            continue
        try:
            link = find_link_by_reference(req["reference_id"], s)
        except RazorpayError:
            continue
        if link and store.save_link(link, req["customer_id"], s.razorpay_mode):
            found.append(link["id"])
    return found
