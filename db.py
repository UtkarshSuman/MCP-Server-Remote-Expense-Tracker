"""
Multi-tenant PostgreSQL database layer for Expense Tracker MCP Server.

Every table is scoped by `user_id` so multiple authenticated users safely share
a single PostgreSQL database (Render Free PostgreSQL, Neon, Supabase, or local).
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Callable, Optional

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

log = logging.getLogger("expense-tracker.db")

DEFAULT_CATEGORIES = [
    "Food", "Groceries", "Transport", "Housing", "Utilities", "Health",
    "Entertainment", "Shopping", "Travel", "Education", "Subscriptions",
    "Insurance", "Personal Care", "Gifts", "Other",
]

DEFAULT_ALIASES = {
    "Food": [
        "lunch", "dinner", "breakfast", "snack", "snacks", "restaurant", "cafe", "coffee",
        "tea", "takeaway", "swiggy", "zomato", "eating out", "meal", "meals", "dining",
    ],
    "Groceries": [
        "grocery", "vegetables", "fruits", "supermarket", "kirana", "bigbasket",
        "blinkit", "zepto", "milk",
    ],
    "Transport": [
        "taxi", "cab", "uber", "ola", "fuel", "petrol", "diesel", "metro", "bus",
        "train", "auto", "rickshaw", "parking", "toll", "commute",
    ],
    "Housing": ["rent", "mortgage", "maintenance", "repairs", "furniture", "society"],
    "Utilities": [
        "electricity", "water", "internet", "wifi", "broadband", "gas", "phone",
        "mobile", "recharge", "bills", "bill",
    ],
    "Health": [
        "medical", "medicine", "medicines", "doctor", "pharmacy", "hospital", "gym",
        "fitness", "dentist",
    ],
    "Entertainment": ["movie", "movies", "cinema", "games", "gaming", "concert", "outing", "party"],
    "Shopping": ["clothes", "clothing", "shoes", "electronics", "amazon", "flipkart", "gadgets"],
    "Travel": ["flight", "flights", "hotel", "vacation", "holiday", "trip", "airbnb"],
    "Education": ["course", "courses", "books", "book", "tuition", "school", "college", "fees", "udemy"],
    "Subscriptions": ["netflix", "spotify", "prime", "youtube", "subscription", "membership", "hotstar"],
    "Insurance": ["premium", "lic", "policy"],
    "Personal Care": ["salon", "haircut", "grooming", "skincare", "spa", "beauty"],
    "Gifts": ["gift", "present", "donation", "charity"],
    "Other": ["misc", "miscellaneous", "others", "general", "uncategorized"],
}

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS citext;

CREATE TABLE IF NOT EXISTS categories (
    user_id     TEXT NOT NULL,
    name        CITEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, name)
);

CREATE TABLE IF NOT EXISTS expenses (
    id             BIGSERIAL PRIMARY KEY,
    user_id        TEXT NOT NULL,
    date           DATE NOT NULL,
    amount         NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
    category       CITEXT NOT NULL,
    subcategory    TEXT NOT NULL DEFAULT '',
    merchant       TEXT NOT NULL DEFAULT '',
    description    TEXT NOT NULL DEFAULT '',
    payment_method TEXT NOT NULL DEFAULT 'other',
    tags           TEXT NOT NULL DEFAULT '',
    recurring_id   BIGINT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at     TIMESTAMPTZ,
    FOREIGN KEY (user_id, category)
        REFERENCES categories(user_id, name) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_expenses_user_date     ON expenses(user_id, date);
CREATE INDEX IF NOT EXISTS idx_expenses_user_category ON expenses(user_id, category);
CREATE INDEX IF NOT EXISTS idx_expenses_user_deleted  ON expenses(user_id, deleted_at);

CREATE TABLE IF NOT EXISTS budgets (
    id               BIGSERIAL PRIMARY KEY,
    user_id          TEXT NOT NULL,
    category         CITEXT NOT NULL,
    monthly_limit    NUMERIC(12, 2) NOT NULL CHECK (monthly_limit > 0),
    alert_threshold  DOUBLE PRECISION NOT NULL DEFAULT 0.8,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, category)
);

CREATE TABLE IF NOT EXISTS recurring (
    id              BIGSERIAL PRIMARY KEY,
    user_id         TEXT NOT NULL,
    name            TEXT NOT NULL,
    amount          NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
    category        CITEXT NOT NULL,
    merchant        TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    payment_method  TEXT NOT NULL DEFAULT 'other',
    tags            TEXT NOT NULL DEFAULT '',
    frequency       TEXT NOT NULL,
    next_due        DATE NOT NULL,
    end_date        DATE,
    active          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_recurring_user_active_due
    ON recurring(user_id, active, next_due);

CREATE TABLE IF NOT EXISTS category_aliases (
    user_id   TEXT NOT NULL,
    alias     CITEXT NOT NULL,
    category  CITEXT NOT NULL,
    PRIMARY KEY (user_id, alias),
    FOREIGN KEY (user_id, category)
        REFERENCES categories(user_id, name) ON UPDATE CASCADE ON DELETE CASCADE
);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_database_url() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    if not raw:
        raise RuntimeError(
            "DATABASE_URL is not set. Provide a PostgreSQL connection string "
            "(e.g. from Render PostgreSQL)."
        )
    # Render sometimes supplies legacy 'postgres://' URLs; psycopg expects 'postgresql://'.
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    return raw


_pool: Optional[ConnectionPool] = None
_pool_lock = threading.Lock()
_schema_initialized = False
_prepared_users: dict[str, str] = {}
_prep_lock = threading.Lock()


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            url = get_database_url()
            min_size = int(os.environ.get("DB_POOL_MIN", "1"))
            max_size = int(os.environ.get("DB_POOL_MAX", "5"))
            _pool = ConnectionPool(
                conninfo=url,
                min_size=min_size,
                max_size=max_size,
                open=True,
                kwargs={"row_factory": dict_row},
            )
            log.info("PostgreSQL connection pool initialized (min=%d, max=%d)", min_size, max_size)
    return _pool


def init_schema() -> None:
    """Create tables and indexes idempotently once per process."""
    global _schema_initialized
    if _schema_initialized:
        return
    with _prep_lock:
        if _schema_initialized:
            return
        pool = get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(SCHEMA)
            conn.commit()
        _schema_initialized = True
        log.info("PostgreSQL schema verified/initialized.")


def close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None
            log.info("PostgreSQL connection pool closed.")


def _seed_user(conn: psycopg.Connection, user_id: str) -> None:
    """Seed default categories and aliases for a user (idempotent)."""
    now = utc_now()
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO categories(user_id, name, created_at) "
            "VALUES (%s, %s, %s) ON CONFLICT (user_id, name) DO NOTHING",
            [(user_id, cat, now) for cat in DEFAULT_CATEGORIES],
        )
        cur.executemany(
            "INSERT INTO category_aliases(user_id, alias, category) "
            "VALUES (%s, %s, %s) ON CONFLICT (user_id, alias) DO NOTHING",
            [
                (user_id, alias, cat)
                for cat, aliases in DEFAULT_ALIASES.items()
                for alias in aliases
                if cat in DEFAULT_CATEGORIES
            ],
        )


def prepare_user(
    user_id: str,
    recurring_runner: Optional[Callable[[psycopg.Connection, str, str], list[dict]]] = None,
) -> None:
    """Ensure schema exists, default categories/aliases are seeded, and due recurring
    expenses are processed (at most once per user per day per process)."""
    init_schema()
    today = date.today().isoformat()
    if _prepared_users.get(user_id) == today:
        return
    with _prep_lock:
        if _prepared_users.get(user_id) == today:
            return
        pool = get_pool()
        created: list[dict] = []
        with pool.connection() as conn:
            try:
                _seed_user(conn, user_id)
                if recurring_runner is not None:
                    created = recurring_runner(conn, user_id, today)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if created:
            log.info("Auto-created %d recurring expense(s) for user '%s'", len(created), user_id)
        _prepared_users[user_id] = today


@contextmanager
def user_db(
    user_id: str,
    recurring_runner: Optional[Callable[[psycopg.Connection, str, str], list[dict]]] = None,
):
    """Yield a pooled PostgreSQL connection prepared for `user_id`.
    Commits on clean exit, rolls back on exception."""
    prepare_user(user_id, recurring_runner=recurring_runner)
    pool = get_pool()
    with pool.connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def serialize_value(val):
    """Convert Postgres-native types to JSON-friendly primitives."""
    if isinstance(val, Decimal):
        return round(float(val), 2)
    if isinstance(val, datetime):
        return val.isoformat(timespec="seconds")
    if isinstance(val, date):
        return val.isoformat()
    return val
