"""Postgres advisory locks, so jobs that share data never overlap."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import TupleRow

PRICES_LOCK = 7_301_2101  # held by the price job; the screen waits on it


@contextmanager
def try_lock(conn: psycopg.Connection[TupleRow], key: int) -> Iterator[bool]:
    """Yield True if the lock was free (and is now held), False if another job holds it."""
    row = conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()
    acquired = bool(row and row[0])
    try:
        yield acquired
    finally:
        if acquired:
            conn.execute("SELECT pg_advisory_unlock(%s)", (key,))


@contextmanager
def hold_lock(conn: psycopg.Connection[TupleRow], key: int) -> Iterator[None]:
    """Wait for the lock, hold it for the block."""
    conn.execute("SELECT pg_advisory_lock(%s)", (key,))
    try:
        yield
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
