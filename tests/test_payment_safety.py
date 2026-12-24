"""Slow, broken and repeated requests. Razorpay is replaced by a small fake that,
like the real one (per its docs), refuses a second link with the same reference_id."""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app import links, razorpay_client
from app.main import create_app

from .conftest import make_settings


class FakeRazorpay:
    def __init__(self, delay: float = 0.0):
        self.delay, self.mode, self.lookup_works = delay, "ok", True
        self.links: dict[str, dict] = {}
        self.creates = 0
        self.lock = threading.Lock()

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if not self.lookup_works:
                raise httpx.ConnectError("down")
            ref = request.url.params.get("reference_id")
            if ref:
                return httpx.Response(200, json={"payment_links": [l for l in self.links.values() if l["reference_id"] == ref]})
            return httpx.Response(200, json=self.links[request.url.path.rsplit("/", 1)[1]])
        time.sleep(self.delay)
        if self.mode == "down":
            raise httpx.ConnectError("down")
        if self.mode == "reject":
            return httpx.Response(400, json={"error": {"description": "amount is invalid"}})
        body = json.loads(request.content)
        with self.lock:
            self.creates += 1
            if any(l["reference_id"] == body["reference_id"] for l in self.links.values()):
                return httpx.Response(400, json={"error": {"description": "payment link creation with reference ID already attempted"}})
            link = {"id": f"plink_{len(self.links) + 1}", "short_url": "https://example.test/l", "status": "created",
                    "amount": body["amount"], "reference_id": body["reference_id"]}
            self.links[link["id"]] = link
        if self.mode == "lost_reply":  # the link exists, but we never hear about it
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json=link)


@pytest.fixture
def rzp(monkeypatch):
    fake = FakeRazorpay()
    monkeypatch.setattr(razorpay_client, "new_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
    return fake


@pytest.fixture
def api(tmp_path, rzp):
    return TestClient(create_app(make_settings(tmp_path, razorpay_key_id="rzp_test_x", razorpay_key_secret="x")),
                      raise_server_exceptions=False)


def tool(api, auth, name, **body):
    r = api.post(f"/tools/{name}", json=body, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def paid(api, link: dict, event_id: str | None = None):
    body = json.dumps({"event": "payment_link.paid", "payload": {"payment_link": {"entity": {**link, "status": "paid"}}}}).encode()
    headers = {"X-Razorpay-Signature": hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()}
    if event_id:
        headers["X-Razorpay-Event-Id"] = event_id
    r = api.post("/webhooks/razorpay", content=body, headers=headers)
    assert r.status_code == 200
    return r.json()["result"]


def store(api):
    return api.app.state.store


def outcomes(api, cid, name):
    return [o for o in store(api).outcomes() if o["customer_id"] == cid and o["outcome"] == name]


# --- one link per failed payment

@pytest.mark.parametrize("mock_mode", [False, True])
def test_50_requests_at_once_create_one_link(tmp_path, rzp, auth, monkeypatch, mock_mode):
    keys = {} if mock_mode else {"razorpay_key_id": "rzp_test_x", "razorpay_key_secret": "x"}
    rzp.delay = 0.3  # without a delay the race often doesn't show
    if mock_mode:
        real = links.create_payment_link
        monkeypatch.setattr(links, "create_payment_link", lambda *a: (time.sleep(0.3), real(*a))[1])
    api = TestClient(create_app(make_settings(tmp_path, **keys)))
    start = threading.Barrier(50)

    def ask(_):
        start.wait()
        return tool(api, auth, "create_payment_link", customer_id="CUST-006")

    with ThreadPoolExecutor(50) as pool:
        replies = list(pool.map(ask, range(50)))
    assert all(r["ok"] for r in replies)
    assert len({r["link_id"] for r in replies}) == 1
    assert sum(not r["reused"] for r in replies) == 1
    assert len(store(api).links()) == 1 and len(outcomes(api, "CUST-006", "link_sent")) == 1
    if not mock_mode:
        assert rzp.creates == 1


# --- the reply from Razorpay gets lost

def test_lost_reply_is_found_by_looking_the_link_up(api, rzp, auth):
    rzp.mode = "lost_reply"
    r = tool(api, auth, "create_payment_link", customer_id="CUST-006")
    assert r["ok"] and r["link_id"] == "plink_1"
    assert [l["link_id"] for l in store(api).links()] == ["plink_1"]


def test_lost_reply_with_lookup_down_recovers_on_the_next_request(api, rzp, auth):
    rzp.mode, rzp.lookup_works = "lost_reply", False
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["ok"] is False
    rzp.mode, rzp.lookup_works = "ok", True
    r = tool(api, auth, "create_payment_link", customer_id="CUST-006")
    assert r["ok"] and r["link_id"] == "plink_1" and rzp.creates == 1


def test_customer_pays_a_lost_link(api, rzp, auth):
    rzp.mode, rzp.lookup_works = "lost_reply", False
    tool(api, auth, "create_payment_link", customer_id="CUST-006")
    assert store(api).links() == []
    assert paid(api, rzp.links["plink_1"], "evt_1") == "paid"
    assert store(api).status("CUST-006") == "recovered"
    assert api.get("/api/state").json()["metrics"]["recovered_inr"] == 18000


def test_refresh_finds_lost_links_and_their_payments(api, rzp, auth):
    rzp.mode, rzp.lookup_works = "lost_reply", False
    tool(api, auth, "create_payment_link", customer_id="CUST-006")
    rzp.lookup_works = True
    rzp.links["plink_1"]["status"] = "paid"
    r = api.post("/api/refresh-payments").json()
    assert r["recovered_links"] == ["plink_1"] and r["paid"] == ["plink_1"]
    assert store(api).status("CUST-006") == "recovered"


def test_crash_between_asking_and_saving_is_recovered(api, rzp, auth, monkeypatch):
    c = store(api).customer("CUST-006")
    ref = razorpay_client.reference_id_for(c)
    assert store(api).claim_link_request(ref, "CUST-006", 30) == "mine"  # then the process dies
    monkeypatch.setattr(links, "STALE_AFTER_S", -1)
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["ok"]
    assert rzp.creates == 1


def test_razorpay_down_is_a_polite_no_and_can_be_retried(api, rzp, auth):
    rzp.mode, rzp.lookup_works = "down", False
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["ok"] is False
    assert api.post("/api/refresh-payments").status_code == 200
    rzp.mode, rzp.lookup_works = "ok", True
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["ok"]


def test_clear_rejection_can_be_retried(api, rzp, auth):
    rzp.mode = "reject"
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["ok"] is False
    rzp.mode = "ok"
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["reused"] is False


# --- repeated and unexpected payment messages

@pytest.mark.parametrize("event_ids", [("e1", "e1", "e1"), ("e1", "e2", "e3"), (None, None, None)])
def test_payment_message_sent_three_times_counts_once(api, rzp, auth, event_ids):
    tool(api, auth, "create_payment_link", customer_id="CUST-006")
    assert [paid(api, rzp.links["plink_1"], e) for e in event_ids] == ["paid", "duplicate", "duplicate"]
    assert len(outcomes(api, "CUST-006", "paid_via_link")) == 1


def test_payment_for_an_unknown_link_is_kept_for_review(api):
    assert paid(api, {"id": "plink_other", "amount": 5000, "reference_id": "someone-else"}, "e1") == "unmatched"
    assert [p["link_id"] for p in api.get("/api/state").json()["unmatched_payments"]] == ["plink_other"]


# --- who may get a link, and what later events may change

@pytest.mark.parametrize("cid", ["CUST-005", "CUST-007", "CUST-008"])  # no consent, disputed, do-not-call
def test_no_link_or_retry_for_people_we_should_not_chase(api, rzp, auth, cid):
    assert tool(api, auth, "create_payment_link", customer_id=cid)["ok"] is False
    assert tool(api, auth, "schedule_retry", customer_id=cid, retry_date="2099-01-01")["ok"] is False
    assert rzp.links == {}


@pytest.mark.parametrize("outcome", ["wants_to_cancel", "disputes_charge"])
def test_no_link_after_cancelling_or_disputing(api, rzp, auth, outcome):
    tool(api, auth, "record_outcome", customer_id="CUST-006", outcome=outcome)
    assert tool(api, auth, "create_payment_link", customer_id="CUST-006")["ok"] is False
    assert rzp.links == {}


def test_paid_customer_is_not_asked_again_and_stays_recovered(api, rzp, auth):
    tool(api, auth, "create_payment_link", customer_id="CUST-006")
    paid(api, rzp.links["plink_1"], "e1")
    assert "already been received" in tool(api, auth, "create_payment_link", customer_id="CUST-006")["message"]
    for outcome in ("wants_to_cancel", "disputes_charge"):
        tool(api, auth, "record_outcome", customer_id="CUST-006", outcome=outcome)
    assert store(api).status("CUST-006") == "recovered"
    assert len(store(api).escalations()) == 2  # a person still sees both


def test_payment_after_a_dispute_goes_to_a_person(api, rzp, auth):
    tool(api, auth, "create_payment_link", customer_id="CUST-006")
    tool(api, auth, "record_outcome", customer_id="CUST-006", outcome="disputes_charge")
    assert paid(api, rzp.links["plink_1"], "e1") == "paid"
    assert store(api).status("CUST-006") == "handed_off"
    assert "refund" in store(api).escalations()[0]["reason"]


def test_same_retry_date_is_booked_once(api, auth):
    from .conftest import ist_today_at
    from datetime import timedelta
    day = (ist_today_at(11).date() + timedelta(days=2)).isoformat()
    for _ in range(3):
        assert tool(api, auth, "schedule_retry", customer_id="CUST-001", retry_date=day)["ok"]
    assert len(store(api).retries()) == 1
