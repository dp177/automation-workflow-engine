from __future__ import annotations

import os
import pathlib

import psycopg
from psycopg.rows import dict_row

SCHEMA_PATH = pathlib.Path(__file__).with_name("schema.sql")


# The free tier gives one Postgres instance for all three demos, so each service
# owns a named schema instead of sharing "public". Every connection pins
# search_path to its own schema, so no table is ever created or read across them.
SCHEMA = "engine"


def connect(conninfo: str | None = None) -> psycopg.Connection:
    conn = psycopg.connect(conninfo or os.environ["WORKFLOW_DSN"],
                           row_factory=dict_row, autocommit=True)
    conn.execute(f"create schema if not exists {SCHEMA}")
    conn.execute(f"set search_path to {SCHEMA}")
    return conn


def apply_schema(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute(SCHEMA_PATH.read_text())


def truncate_all(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute("truncate audit_events, step_attempts, workflow_steps, workflow_runs, "
                     "crm_deals, crm_contacts, webhook_receipts restart identity cascade")
