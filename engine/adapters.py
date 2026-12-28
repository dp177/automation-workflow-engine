"""External systems, behind interfaces so they can be simulated for free (D8).

The CRM adapter is the one that matters: it must be idempotent by key, because a
retry after a timeout cannot know whether the first call landed.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol

from psycopg.types.json import Jsonb


class TransientError(Exception):
    """Retryable: timeout, 5xx, connection reset."""


class PermanentError(Exception):
    """Do not retry: 4xx that will not change."""


class AmbiguousError(Exception):
    """The call may or may not have landed. Needs reconciliation, not a blind retry."""


class Classifier(Protocol):
    def classify(self, text: str) -> str: ...


class KeywordClassifier:
    """Deterministic stand-in for the LLM classification step."""

    def classify(self, text: str) -> str:
        low = text.lower()
        if any(w in low for w in ("refund", "return", "money back")):
            return "refund_request"
        if any(w in low for w in ("price", "quote", "cost", "plan")):
            return "pricing_question"
        if any(w in low for w in ("demo", "call", "meeting")):
            return "demo_request"
        return "other"


class Crm:
    def __init__(self, conn):
        self.conn = conn

    def upsert_contact(self, external_key: str, phone: str | None, name: str | None) -> str:
        with self.conn.transaction():
            row = self.conn.execute(
                "insert into crm_contacts (external_key, phone, name) values (%s,%s,%s) "
                "on conflict (external_key) do update set phone = coalesce(excluded.phone, crm_contacts.phone), "
                "name = coalesce(excluded.name, crm_contacts.name) returning id",
                (external_key, phone, name),
            ).fetchone()
        return str(row["id"])

    def create_deal(self, contact_id: str, external_key: str, stage: str, intent: str) -> str:
        """One deal per external key, enforced by the unique index (D5)."""
        with self.conn.transaction():
            row = self.conn.execute(
                "insert into crm_deals (contact_id, external_key, stage, intent) "
                "values (%s,%s,%s,%s) on conflict (external_key) do nothing returning id",
                (contact_id, external_key, stage, intent),
            ).fetchone()
            if row is None:
                existing = self.conn.execute(
                    "select id from crm_deals where external_key = %s", (external_key,)
                ).fetchone()
                return str(existing["id"])
        return str(row["id"])
