"""Token bucket in Postgres.

Rate limits live in the database, not in the process, so two workers cannot each
spend the same allowance (decision D1: the database owns the invariant).

    allowed, remaining = take(conn, "wa:91999", capacity=30, refill_per_second=0.5)
"""
from __future__ import annotations


def take(conn, key: str, capacity: float, refill_per_second: float,
         cost: float = 1.0) -> tuple[bool, float]:
    """Refill from elapsed time, then spend one unit if there is one."""
    with conn.transaction():
        row = conn.execute(
            "insert into rate_limit_buckets (key, tokens, updated_at) values (%s, %s, now()) "
            "on conflict (key) do update set "
            "  tokens = least(%s, rate_limit_buckets.tokens + "
            "                  extract(epoch from (now() - rate_limit_buckets.updated_at)) * %s), "
            "  updated_at = now() "
            "returning tokens",
            (key, capacity, capacity, refill_per_second),
        ).fetchone()
        remaining = float(row["tokens"])
        if remaining < cost:
            return False, remaining
        row = conn.execute(
            "update rate_limit_buckets set tokens = tokens - %s where key = %s returning tokens",
            (cost, key),
        ).fetchone()
        return True, float(row["tokens"])
