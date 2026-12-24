"""SQLite storage. Fine for a demo; production would use Postgres."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from .config import Settings
from .models import Customer

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'          -- open | recovered | cancelled | handed_off
);
CREATE TABLE IF NOT EXISTS call_attempts (
    attempt_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'dialling',    -- dialling | connected | no_answer | busy | failed
    duration_s REAL,
    interaction_id TEXT,
    failure_reason TEXT,
    final_variables TEXT,
    transcript TEXT,
    simulated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS payment_links (
    link_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    reference_id TEXT UNIQUE NOT NULL,
    short_url TEXT NOT NULL,
    amount_inr INTEGER NOT NULL,
    status TEXT NOT NULL,                       -- created | paid | expired | cancelled
    mode TEXT NOT NULL,                         -- test | mock
    created_at TEXT NOT NULL,
    paid_at TEXT
);
-- One row per failed payment, written BEFORE Razorpay is asked for a link.
-- Whoever inserts it creates the link; everyone else waits for that link.
CREATE TABLE IF NOT EXISTS link_requests (
    reference_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    state TEXT NOT NULL,                        -- creating | unclear | done
    started_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS unmatched_payments (
    link_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    promise_date TEXT,
    notes TEXT,
    source TEXT NOT NULL,                       -- tool | webhook | razorpay
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    retry_date TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS escalations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool TEXT NOT NULL,
    customer_id TEXT,
    request TEXT,
    response TEXT,
    ok INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.settings.db_path, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()  # closing without a commit rolls back

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """Takes the write lock first, so what is read here can't change before the write."""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            yield c

    def load_seed(self, reset: bool = False) -> dict[str, Any]:
        """Load the fictional customers. Relative dates are resolved against today so the demo works any day."""
        seed = json.loads(Path(self.settings.customers_file).read_text())
        today = datetime.now(ZoneInfo(self.settings.timezone)).date()
        with self.conn() as c:
            if reset:
                for t in ("customers", "call_attempts", "payment_links", "outcomes", "retries", "escalations", "tool_log",
                          "link_requests", "webhook_events", "unmatched_payments"):
                    c.execute(f"DELETE FROM {t}")
            for raw in seed["customers"]:
                cust = dict(raw)
                if "failed_days_ago" in cust:
                    cust["failed_at"] = (today - timedelta(days=cust.pop("failed_days_ago"))).isoformat()
                if "payday_in_days" in cust:
                    cust["payday_day"] = (today + timedelta(days=cust.pop("payday_in_days"))).day
                cust.setdefault("payday_day", None)
                c.execute("INSERT OR IGNORE INTO customers(customer_id, data) VALUES (?, ?)",
                          (cust["customer_id"], json.dumps(cust)))
        return seed["merchant"]

    def merchant(self) -> dict[str, Any]:
        return json.loads(Path(self.settings.customers_file).read_text())["merchant"]

    def customers(self) -> list[Customer]:
        with self.conn() as c:
            rows = c.execute("SELECT data FROM customers ORDER BY customer_id").fetchall()
        return [Customer.from_dict(json.loads(r["data"])) for r in rows]

    def customer(self, customer_id: str) -> Customer | None:
        with self.conn() as c:
            row = c.execute("SELECT data FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
        return Customer.from_dict(json.loads(row["data"])) if row else None

    def update_customer(self, customer: Customer) -> None:
        with self.conn() as c:
            c.execute("UPDATE customers SET data = ? WHERE customer_id = ?",
                      (json.dumps(customer.to_dict()), customer.customer_id))

    def set_status(self, customer_id: str, status: str) -> bool:
        """Closes an open customer. The first closing status wins, so a later event can't erase it."""
        with self.conn() as c:
            return c.execute("UPDATE customers SET status = ? WHERE customer_id = ? AND status = 'open'",
                             (status, customer_id)).rowcount == 1

    def status(self, customer_id: str) -> str:
        return self.statuses().get(customer_id, "open")

    def statuses(self) -> dict[str, str]:
        with self.conn() as c:
            return {r["customer_id"]: r["status"] for r in c.execute("SELECT customer_id, status FROM customers")}

    def add_attempt(self, attempt_id: str, customer_id: str, simulated: bool = False) -> None:
        with self.conn() as c:
            c.execute("INSERT OR IGNORE INTO call_attempts(attempt_id, customer_id, created_at, simulated) VALUES (?,?,?,?)",
                      (attempt_id, customer_id, now_iso(), int(simulated)))

    def update_attempt(self, attempt_id: str, customer_id: str, **fields: Any) -> None:
        self.add_attempt(attempt_id, customer_id, simulated=bool(fields.pop("simulated", False)))
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.conn() as c:
            c.execute(f"UPDATE call_attempts SET {cols} WHERE attempt_id = ?", (*fields.values(), attempt_id))

    def attempts(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM call_attempts ORDER BY created_at DESC")]

    def link_by_reference(self, reference_id: str) -> dict[str, Any] | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM payment_links WHERE reference_id = ?", (reference_id,)).fetchone()
        return dict(row) if row else None

    def claim_link_request(self, reference_id: str, customer_id: str, stale_after_s: float) -> str:
        """'mine': create the link. 'check': an earlier try ended unclear, ask Razorpay first. 'wait': someone else is on it."""
        now = time.time()
        with self.write() as c:
            row = c.execute("SELECT state, started_at FROM link_requests WHERE reference_id = ?", (reference_id,)).fetchone()
            if row is None:
                c.execute("INSERT INTO link_requests VALUES (?,?,'creating',?)", (reference_id, customer_id, now))
                return "mine"
            crashed = row["state"] == "creating" and now - row["started_at"] > stale_after_s
            if row["state"] == "unclear" or crashed:
                c.execute("UPDATE link_requests SET state = 'creating', started_at = ? WHERE reference_id = ?", (now, reference_id))
                return "check"
            return "wait"

    def link_request_unclear(self, reference_id: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE link_requests SET state = 'unclear' WHERE reference_id = ? AND state = 'creating'", (reference_id,))

    def drop_link_request(self, reference_id: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM link_requests WHERE reference_id = ? AND state = 'creating'", (reference_id,))

    def open_link_requests(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM link_requests WHERE state != 'done'")]

    @staticmethod
    def _save_link(c: sqlite3.Connection, link: dict[str, Any], customer_id: str, mode: str) -> bool:
        saved = c.execute(
            "INSERT OR IGNORE INTO payment_links(link_id, customer_id, reference_id, short_url, amount_inr, status, mode, created_at)"
            " VALUES (?,?,?,?,?,'created',?,?)",
            (link["id"], customer_id, link["reference_id"], link.get("short_url") or "", link["amount"] // 100, mode, now_iso())
        ).rowcount == 1
        c.execute("UPDATE link_requests SET state = 'done' WHERE reference_id = ?", (link["reference_id"],))
        if saved:
            c.execute("INSERT INTO outcomes(customer_id, outcome, source, created_at) VALUES (?,'link_sent','tool',?)",
                      (customer_id, now_iso()))
        return saved

    def save_link(self, link: dict[str, Any], customer_id: str, mode: str) -> bool:
        """Link, request state and outcome are saved together or not at all."""
        with self.write() as c:
            return self._save_link(c, link, customer_id, mode)

    def record_payment(self, entity: dict[str, Any], mode: str, event_id: str | None = None) -> str:
        """Applies one 'link paid' message, in one transaction. Returns what happened."""
        with self.write() as c:
            if event_id and c.execute("INSERT OR IGNORE INTO webhook_events VALUES (?,?)", (event_id, now_iso())).rowcount == 0:
                return "duplicate"
            link_id, ref = entity["id"], entity.get("reference_id")
            row = c.execute("SELECT * FROM payment_links WHERE link_id = ?", (link_id,)).fetchone()
            if row is None and ref:
                # We asked for this link but never heard back. The payment proves it exists.
                req = c.execute("SELECT customer_id FROM link_requests WHERE reference_id = ? AND state != 'done'", (ref,)).fetchone()
                if req and entity.get("amount"):
                    self._save_link(c, entity, req["customer_id"], mode)
                    row = c.execute("SELECT * FROM payment_links WHERE link_id = ?", (link_id,)).fetchone()
            if row is None:
                c.execute("INSERT OR IGNORE INTO unmatched_payments VALUES (?,?,?)", (link_id, json.dumps(entity), now_iso()))
                return "unmatched"
            if row["status"] == "paid":
                return "duplicate"
            cid = row["customer_id"]
            c.execute("UPDATE payment_links SET status = 'paid', paid_at = ? WHERE link_id = ?", (now_iso(), link_id))
            c.execute("INSERT INTO outcomes(customer_id, outcome, source, created_at) VALUES (?,'paid_via_link','razorpay',?)", (cid, now_iso()))
            was = c.execute("SELECT status FROM customers WHERE customer_id = ?", (cid,)).fetchone()["status"]
            if was == "open":
                c.execute("UPDATE customers SET status = 'recovered' WHERE customer_id = ?", (cid,))
            else:
                c.execute("INSERT INTO escalations(customer_id, reason, created_at) VALUES (?,?,?)",
                          (cid, f"Customer paid after being marked '{was}'. Check whether to refund.", now_iso()))
            return "paid"

    def unmatched_payments(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT link_id, created_at FROM unmatched_payments ORDER BY created_at DESC")]

    def links(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM payment_links ORDER BY created_at DESC")]

    def add_outcome(self, customer_id: str, outcome: str, source: str, promise_date: str | None = None, notes: str | None = None) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO outcomes(customer_id, outcome, promise_date, notes, source, created_at) VALUES (?,?,?,?,?,?)",
                      (customer_id, outcome, promise_date, notes, source, now_iso()))

    def outcomes(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM outcomes ORDER BY id DESC")]

    def add_retry(self, customer_id: str, retry_date: str) -> bool:
        """False if this date is already booked."""
        with self.write() as c:
            if c.execute("SELECT 1 FROM retries WHERE customer_id = ? AND retry_date = ?", (customer_id, retry_date)).fetchone():
                return False
            c.execute("INSERT INTO retries(customer_id, retry_date, created_at) VALUES (?,?,?)", (customer_id, retry_date, now_iso()))
            c.execute("INSERT INTO outcomes(customer_id, outcome, promise_date, source, created_at) VALUES (?,'retry_scheduled',?,'tool',?)",
                      (customer_id, retry_date, now_iso()))
            return True

    def retries(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM retries ORDER BY id DESC")]

    def add_escalation(self, customer_id: str, reason: str) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO escalations(customer_id, reason, created_at) VALUES (?,?,?)", (customer_id, reason, now_iso()))

    def escalations(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM escalations ORDER BY id DESC")]

    def log_tool(self, tool: str, customer_id: str | None, request: Any, response: Any, ok: bool) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO tool_log(tool, customer_id, request, response, ok, created_at) VALUES (?,?,?,?,?,?)",
                      (tool, customer_id, json.dumps(request, default=str), json.dumps(response, default=str), int(ok), now_iso()))

    def tool_log(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM tool_log ORDER BY id DESC LIMIT ?", (limit,))]
