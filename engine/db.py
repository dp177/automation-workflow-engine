from __future__ import annotations

import os
import pathlib

import psycopg
from psycopg.rows import dict_row

SCHEMA_PATH = pathlib.Path(__file__).with_name("schema.sql")


def connect(conninfo: str | None = None) -> psycopg.Connection:
    return psycopg.connect(conninfo or os.environ["WORKFLOW_DSN"],
                           row_factory=dict_row, autocommit=True)


def apply_schema(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute(SCHEMA_PATH.read_text())


def truncate_all(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute("truncate audit_events, step_attempts, workflow_steps, workflow_runs, "
                     "crm_deals, crm_contacts, webhook_receipts restart identity cascade")
