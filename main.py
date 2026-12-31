"""
Expense Tracker Remote MCP Server (FastMCP + PostgreSQL + Google OAuth 2.1)
===========================================================================

Multi-tenant remote MCP server designed for ChatGPT, Claude, and Gemini,
backed by PostgreSQL (Render Free PostgreSQL or any standard Postgres URL).

Modules:
  auth.py   Google OAuth 2.1 proxy (open multi-user, optional ALLOWED_USERS)
            + optional API-key mode for local HTTP testing
  db.py     Multi-tenant PostgreSQL connection pool, schema, seeding
  main.py   MCP tools, resources, prompts, /health probe, HTTP/stdio entrypoint

Category safety (all modes):
  1. exact match (case-insensitive)             "food"     -> Food
  2. alias match                                "lunch"    -> Food
  3. fuzzy match (typo protection)              "Fod"      -> Food
  4. otherwise, depends on EXPENSE_CATEGORY_MODE:
       auto      (default) create the new category
       strict    reject and suggest the closest existing ones
       fallback  file it under "Other"

IMPORTANT: in stdio mode never print() to stdout. Logging goes to stderr.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import difflib
import hashlib
import io
import json
import logging
import os
import re
import secrets
import statistics
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.skills.provider import SkillsDirectoryProvider
from starlette.responses import PlainTextResponse

import auth
import db as pg

# Load local .env if present (no-op in Render where env vars are injected).
load_dotenv()

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [expense-tracker] %(levelname)s %(message)s",
)
log = logging.getLogger("expense-tracker")

CURRENCY = os.environ.get("EXPENSE_CURRENCY", "INR")
CATEGORY_MODE = os.environ.get("EXPENSE_CATEGORY_MODE", "auto").strip().lower()
if CATEGORY_MODE not in {"auto", "strict", "fallback"}:
    CATEGORY_MODE = "auto"
FUZZY_CUTOFF = float(os.environ.get("EXPENSE_FUZZY_CUTOFF", "0.84"))
FALLBACK_CATEGORY = "Other"
MAX_CSV_ROWS = 5000
MAX_CSV_BYTES = 2_000_000

FREQUENCIES = ("daily", "weekly", "biweekly", "monthly", "quarterly", "yearly")
OVERALL_BUDGET = "*"


# --------------------------------------------------------------------------- #
# Database session helper
# --------------------------------------------------------------------------- #
@contextmanager
def db():
    """Yield `(conn, user_id)` scoped to the authenticated user."""
    user_id = auth.current_user()
    with pg.user_db(user_id, recurring_runner=run_recurring) as conn:
        yield conn, user_id


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
def r2(x) -> float:
    return round(float(x or 0), 2)


def parse_date(value: Optional[str], default_today: bool = True) -> Optional[str]:
    """Accept YYYY-MM-DD, 'today', 'yesterday'. Returns ISO YYYY-MM-DD string."""
    if value is None or str(value).strip() == "":
        return date.today().isoformat() if default_today else None
    v = str(value).strip().lower()
    if v == "today":
        return date.today().isoformat()
    if v == "yesterday":
        return (date.today() - timedelta(days=1)).isoformat()
    try:
        return datetime.strptime(v, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ToolError(f"Invalid date '{value}'. Use YYYY-MM-DD, 'today' or 'yesterday'.")


def check_amount(amount) -> float:
    try:
        a = float(amount)
    except (TypeError, ValueError):
        raise ToolError(f"Invalid amount: {amount!r}")
    if a <= 0 or a > 1_000_000_000:
        raise ToolError("Amount must be greater than 0 and below 1,000,000,000.")
    return round(a, 2)


def norm_category(name: Optional[str]) -> str:
    """Validate and tidy a category name (collapse spaces, Title Case if all lowercase)."""
    n = re.sub(r"\s+", " ", (name or "").strip())
    if not n:
        raise ToolError("Category is required.")
    if len(n) > 40 or not re.fullmatch(r"[\w &/'().+-]+", n):
        raise ToolError("Category must be 1-40 characters (letters, numbers, spaces, & / ' ( ) . + -).")
    return n.title() if n.islower() else n


def tags_to_db(tags) -> str:
    if not tags:
        return ""
    if isinstance(tags, str):
        tags = tags.split(",")
    cleaned = sorted({t.strip().lower().replace(",", "") for t in tags if t and t.strip()})
    return "," + ",".join(cleaned) + "," if cleaned else ""


def tags_from_db(s: str) -> list[str]:
    return [t for t in (s or "").split(",") if t]


def ensure_category(conn, user_id: str, name: str) -> str:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name FROM categories WHERE user_id = %s AND name = %s",
            (user_id, name),
        )
        row = cur.fetchone()
        if row:
            return row["name"]
        cur.execute(
            "INSERT INTO categories(user_id, name, created_at) VALUES (%s, %s, %s)",
            (user_id, name, pg.utc_now()),
        )
    return name


_NOTE_TEXT = {
    "alias": "'{raw}' is an alias, so it was filed under existing category '{used}'.",
    "fuzzy": "'{raw}' looked like a typo of existing category '{used}', so it was used instead.",
    "created": "'{raw}' is a new category and was created.",
    "would_create": "'{raw}' is not an existing category; it would be created.",
    "fallback": "'{raw}' is not a known category, so it was filed under '{used}'.",
}


def _add_note(notes, raw: str, used: str, method: str) -> None:
    if notes is not None:
        notes.append({
            "input": raw,
            "used": used,
            "method": method,
            "message": _NOTE_TEXT[method].format(raw=raw, used=used),
        })


def resolve_category(
    conn,
    user_id: str,
    name: str,
    create: bool = True,
    notes: Optional[list] = None,
) -> str:
    """Map user input onto a predefined category (exact > alias > fuzzy), else apply
    EXPENSE_CATEGORY_MODE: auto = create it, strict = reject, fallback = 'Other'."""
    raw = norm_category(name)
    key = raw.lower()
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM categories WHERE user_id = %s", (user_id,))
        cats = {r["name"].lower(): r["name"] for r in cur.fetchall()}
        if key in cats:
            return cats[key]

        cur.execute(
            "SELECT alias, category FROM category_aliases WHERE user_id = %s",
            (user_id,),
        )
        aliases = {r["alias"].lower(): r["category"] for r in cur.fetchall()}
        if key in aliases:
            _add_note(notes, raw, aliases[key], "alias")
            return aliases[key]

    match = difflib.get_close_matches(key, list(cats) + list(aliases), n=1, cutoff=FUZZY_CUTOFF)
    if match:
        used = cats.get(match[0]) or aliases[match[0]]
        _add_note(notes, raw, used, "fuzzy")
        return used

    if CATEGORY_MODE == "strict":
        close = [cats[c] for c in difflib.get_close_matches(key, list(cats), n=3, cutoff=0.5)]
        hint = f" Closest: {', '.join(close)}." if close else ""
        raise ToolError(
            f"Unknown category '{raw}'.{hint} Allowed: {', '.join(sorted(cats.values()))}. "
            "Create a new one explicitly with add_category."
        )
    if CATEGORY_MODE == "fallback":
        used = cats.get(FALLBACK_CATEGORY.lower())
        if used is None:
            used = FALLBACK_CATEGORY
            if create:
                ensure_category(conn, user_id, used)
        _add_note(notes, raw, used, "fallback")
        return used
    if create:
        ensure_category(conn, user_id, raw)
        _add_note(notes, raw, raw, "created")
    else:
        _add_note(notes, raw, raw, "would_create")
    return raw


def expense_dict(row: dict) -> dict:
    d = {k: pg.serialize_value(v) for k, v in row.items() if k != "user_id"}
    d["amount"] = r2(d.get("amount"))
    d["tags"] = tags_from_db(d.get("tags", ""))
    d["is_deleted"] = d.pop("deleted_at", None) is not None
    return d


def add_months(d: date, n: int) -> date:
    idx = d.month - 1 + n
    y, m = d.year + idx // 12, idx % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def advance(d: date, frequency: str) -> date:
    if frequency == "daily":
        return d + timedelta(days=1)
    if frequency == "weekly":
        return d + timedelta(days=7)
    if frequency == "biweekly":
        return d + timedelta(days=14)
    if frequency == "monthly":
        return add_months(d, 1)
    if frequency == "quarterly":
        return add_months(d, 3)
    if frequency == "yearly":
        return add_months(d, 12)
    raise ToolError(f"Unknown frequency '{frequency}'. Use one of {FREQUENCIES}.")


def month_bounds(month: Optional[str]) -> tuple[str, str, str]:
    """Return (YYYY-MM, first_day, last_day) for a month string (default: current)."""
    if not month:
        month = date.today().strftime("%Y-%m")
    try:
        d = datetime.strptime(month, "%Y-%m").date()
    except ValueError:
        raise ToolError(f"Invalid month '{month}'. Use YYYY-MM.")
    last = calendar.monthrange(d.year, d.month)[1]
    return month, d.isoformat(), date(d.year, d.month, last).isoformat()


def build_where(
    user_id: str,
    start_date=None,
    end_date=None,
    category=None,
    merchant=None,
    payment_method=None,
    tag=None,
    min_amount=None,
    max_amount=None,
    text=None,
) -> tuple[str, list]:
    clauses, params = ["user_id = %s", "deleted_at IS NULL"], [user_id]
    if start_date:
        clauses.append("date >= %s")
        params.append(parse_date(start_date))
    if end_date:
        clauses.append("date <= %s")
        params.append(parse_date(end_date))
    if category:
        clauses.append("category = %s")
        params.append(category.strip())
    if merchant:
        clauses.append("merchant ILIKE %s")
        params.append(f"%{merchant.strip()}%")
    if payment_method:
        clauses.append("LOWER(payment_method) = LOWER(%s)")
        params.append(payment_method.strip())
    if tag:
        clauses.append("tags LIKE %s")
        params.append(f"%,{tag.strip().lower()},%")
    if min_amount is not None:
        clauses.append("amount >= %s")
        params.append(float(min_amount))
    if max_amount is not None:
        clauses.append("amount <= %s")
        params.append(float(max_amount))
    if text:
        like = f"%{text.strip()}%"
        clauses.append(
            "(description ILIKE %s OR merchant ILIKE %s OR category::text ILIKE %s "
            "OR subcategory ILIKE %s OR tags ILIKE %s)"
        )
        params.extend([like] * 5)
    return " AND ".join(clauses), params


def insert_expense(
    conn,
    user_id: str,
    *,
    amount,
    category,
    date_str,
    description="",
    merchant="",
    payment_method="other",
    subcategory="",
    tags=None,
    recurring_id=None,
    notes=None,
) -> int:
    cat = resolve_category(conn, user_id, category, notes=notes)
    now = pg.utc_now()
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO expenses(user_id, date, amount, category, subcategory, merchant,
                                    description, payment_method, tags, recurring_id,
                                    created_at, updated_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (
                user_id, date_str, check_amount(amount), cat, subcategory.strip(),
                merchant.strip(), description.strip(),
                (payment_method or "other").strip().lower(),
                tags_to_db(tags), recurring_id, now, now,
            ),
        )
        return cur.fetchone()["id"]


def run_recurring(conn, user_id: str, as_of: str) -> list[dict]:
    """Create expenses for every recurring item due on or before `as_of`."""
    created = []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM recurring WHERE user_id = %s AND active = TRUE AND next_due <= %s",
            (user_id, as_of),
        )
        rows = cur.fetchall()
    for r in rows:
        due = r["next_due"] if isinstance(r["next_due"], date) else date.fromisoformat(str(r["next_due"]))
        end_raw = r["end_date"]
        limit = (end_raw if isinstance(end_raw, date) else date.fromisoformat(str(end_raw))) if end_raw else None
        guard = 0
        while due.isoformat() <= as_of and (limit is None or due <= limit) and guard < 500:
            eid = insert_expense(
                conn,
                user_id,
                amount=r["amount"],
                category=str(r["category"]),
                date_str=due.isoformat(),
                description=r["description"] or r["name"],
                merchant=r["merchant"],
                payment_method=r["payment_method"],
                tags=tags_from_db(r["tags"]),
                recurring_id=r["id"],
            )
            created.append({
                "expense_id": eid,
                "recurring_id": r["id"],
                "name": r["name"],
                "date": due.isoformat(),
                "amount": r2(r["amount"]),
            })
            due = advance(due, r["frequency"])
            guard += 1
        active = False if (limit is not None and due > limit) else True
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE recurring SET next_due = %s, active = %s WHERE user_id = %s AND id = %s",
                (due.isoformat(), active, user_id, r["id"]),
            )
    return created


def period_total(conn, user_id: str, start: str, end: str) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(amount), 0) AS t, COUNT(*) AS n FROM expenses "
            "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s",
            (user_id, start, end),
        )
        row = cur.fetchone()
    return {"total": r2(row["t"]), "count": row["n"]}


def _budget_status(conn, user_id: str, month: str) -> list[dict]:
    month, first, last = month_bounds(month)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT category, SUM(amount) AS t FROM expenses "
            "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
            "GROUP BY category",
            (user_id, first, last),
        )
        spent = {str(r["category"]).lower(): float(r["t"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT * FROM budgets WHERE user_id = %s ORDER BY category",
            (user_id,),
        )
        budgets = cur.fetchall()
    overall = sum(spent.values())
    days_in_month = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
    today = date.today()
    in_progress = first <= today.isoformat() <= last
    out = []
    for b in budgets:
        cat_str = str(b["category"])
        limit_val = float(b["monthly_limit"])
        s = overall if cat_str == OVERALL_BUDGET else spent.get(cat_str.lower(), 0.0)
        pct = s / limit_val
        status = "exceeded" if pct >= 1 else "warning" if pct >= b["alert_threshold"] else "ok"
        item = {
            "category": "OVERALL" if cat_str == OVERALL_BUDGET else cat_str,
            "limit": r2(limit_val),
            "spent": r2(s),
            "remaining": r2(limit_val - s),
            "percent_used": round(100 * pct, 1),
            "status": status,
        }
        if in_progress and today.day:
            proj = s / today.day * days_in_month
            item["projected_month_end"] = r2(proj)
            item["on_track"] = proj <= limit_val
        out.append(item)
    return out


# --------------------------------------------------------------------------- #
# Server factory & registration
# --------------------------------------------------------------------------- #
def _build_mcp(transport: str) -> FastMCP:
    skills_dir = Path(__file__).parent / "skills"
    providers = [SkillsDirectoryProvider(skills_dir)] if skills_dir.is_dir() else []
    if providers:
        log.info("Loaded MCP skills from %s", skills_dir)
    return FastMCP(
        name="Expense Tracker",
        instructions=(
            "Expense tracker backed by persistent PostgreSQL storage. "
            "Dates are YYYY-MM-DD (also 'today'/'yesterday'). "
            f"Amounts are in {CURRENCY}. Prefer summarize_spending / monthly_report for "
            "analysis instead of listing every expense. delete_expense is a soft delete "
            "and can be undone with restore_expense. Categories are predefined: input is "
            "matched to existing categories (aliases and typo-tolerant) before anything new "
            "is created. If a tool response contains category_note, tell the user what "
            f"happened to the category. Category policy: {CATEGORY_MODE}."
        ),
        auth=auth.build_auth_provider(transport),
        providers=providers,
    )


def register_components(mcp: FastMCP) -> None:
    @mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        """Liveness probe for Render (no user data exposed)."""
        return PlainTextResponse("ok")

    # ============================== EXPENSE CRUD ============================ #
    @mcp.tool()
    def add_expense(
        amount: float,
        category: str,
        date: Optional[str] = None,
        description: str = "",
        merchant: str = "",
        payment_method: str = "other",
        subcategory: str = "",
        tags: Optional[list[str]] = None,
    ) -> dict:
        """Add a single expense. Unknown categories follow the active category policy.

        Args:
            amount: Positive amount (e.g. 249.50).
            category: e.g. Food, Transport, Groceries.
            date: YYYY-MM-DD, 'today' or 'yesterday'. Defaults to today.
            description: Free-text note.
            merchant: Shop / vendor name.
            payment_method: e.g. cash, card, upi, bank_transfer.
            subcategory: Optional finer label (e.g. 'Coffee' under Food).
            tags: Optional list of tags like ['work', 'reimbursable'].
        """
        notes: list = []
        with db() as (conn, user_id):
            eid = insert_expense(
                conn, user_id, amount=amount, category=category, date_str=parse_date(date),
                description=description, merchant=merchant, payment_method=payment_method,
                subcategory=subcategory, tags=tags, notes=notes,
            )
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM expenses WHERE user_id = %s AND id = %s", (user_id, eid))
                row = cur.fetchone()
            out = {"message": "Expense added", "expense": expense_dict(row)}
            if notes:
                out["category_note"] = notes[0]["message"]
            return out

    @mcp.tool()
    def add_expenses_bulk(expenses: list[dict]) -> dict:
        """Add many expenses atomically (all succeed or none are saved).

        Each item needs 'amount' and 'category'; optional keys: date, description,
        merchant, payment_method, subcategory, tags (list).
        """
        if not expenses:
            raise ToolError("Provide at least one expense.")
        if len(expenses) > 1000:
            raise ToolError("Maximum 1000 expenses per call.")
        ids, notes = [], []
        with db() as (conn, user_id):
            for i, e in enumerate(expenses, start=1):
                try:
                    ids.append(insert_expense(
                        conn, user_id, amount=e.get("amount"), category=e.get("category"),
                        date_str=parse_date(e.get("date")), description=e.get("description", ""),
                        merchant=e.get("merchant", ""),
                        payment_method=e.get("payment_method", "other"),
                        subcategory=e.get("subcategory", ""), tags=e.get("tags"),
                        notes=notes,
                    ))
                except ToolError as err:
                    raise ToolError(f"Item #{i} rejected: {err}. Nothing was saved.")
        unique = {(n["input"], n["used"], n["method"]): n["message"] for n in notes}
        out = {"message": f"Added {len(ids)} expenses", "ids": ids}
        if unique:
            out["category_notes"] = list(unique.values())[:50]
        return out

    @mcp.tool()
    def update_expense(
        expense_id: int,
        amount: Optional[float] = None,
        category: Optional[str] = None,
        date: Optional[str] = None,
        description: Optional[str] = None,
        merchant: Optional[str] = None,
        payment_method: Optional[str] = None,
        subcategory: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> dict:
        """Update any fields of an existing (non-deleted) expense. Only provided fields change."""
        sets, params, notes = [], [], []
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM expenses WHERE user_id = %s AND id = %s AND deleted_at IS NULL",
                    (user_id, expense_id),
                )
                if not cur.fetchone():
                    raise ToolError(f"Expense {expense_id} not found.")
            if amount is not None:
                sets.append("amount = %s")
                params.append(check_amount(amount))
            if category is not None:
                sets.append("category = %s")
                params.append(resolve_category(conn, user_id, category, notes=notes))
            if date is not None:
                sets.append("date = %s")
                params.append(parse_date(date))
            if description is not None:
                sets.append("description = %s")
                params.append(description.strip())
            if merchant is not None:
                sets.append("merchant = %s")
                params.append(merchant.strip())
            if payment_method is not None:
                sets.append("payment_method = %s")
                params.append(payment_method.strip().lower())
            if subcategory is not None:
                sets.append("subcategory = %s")
                params.append(subcategory.strip())
            if tags is not None:
                sets.append("tags = %s")
                params.append(tags_to_db(tags))
            if not sets:
                raise ToolError("No fields to update were provided.")
            sets.append("updated_at = %s")
            params.append(pg.utc_now())
            params.extend([user_id, expense_id])
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE expenses SET {', '.join(sets)} WHERE user_id = %s AND id = %s",
                    params,
                )
                cur.execute(
                    "SELECT * FROM expenses WHERE user_id = %s AND id = %s",
                    (user_id, expense_id),
                )
                row = cur.fetchone()
            out = {"message": "Expense updated", "expense": expense_dict(row)}
            if notes:
                out["category_note"] = notes[0]["message"]
            return out

    @mcp.tool()
    def delete_expense(expense_id: int) -> dict:
        """Soft-delete an expense (recoverable with restore_expense)."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE expenses SET deleted_at = %s "
                    "WHERE user_id = %s AND id = %s AND deleted_at IS NULL",
                    (pg.utc_now(), user_id, expense_id),
                )
                if cur.rowcount == 0:
                    raise ToolError(f"Expense {expense_id} not found or already deleted.")
        return {"message": f"Expense {expense_id} deleted. Use restore_expense to undo."}

    @mcp.tool()
    def restore_expense(expense_id: int) -> dict:
        """Restore a soft-deleted expense."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE expenses SET deleted_at = NULL, updated_at = %s "
                    "WHERE user_id = %s AND id = %s AND deleted_at IS NOT NULL",
                    (pg.utc_now(), user_id, expense_id),
                )
                if cur.rowcount == 0:
                    raise ToolError(f"Expense {expense_id} is not in the deleted state.")
        return {"message": f"Expense {expense_id} restored."}

    @mcp.tool()
    def get_expense(expense_id: int) -> dict:
        """Fetch one expense by id (including deleted ones)."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM expenses WHERE user_id = %s AND id = %s",
                    (user_id, expense_id),
                )
                row = cur.fetchone()
                if not row:
                    raise ToolError(f"Expense {expense_id} not found.")
                return expense_dict(row)

    @mcp.tool()
    def list_expenses(
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        category: Optional[str] = None,
        merchant: Optional[str] = None,
        payment_method: Optional[str] = None,
        tag: Optional[str] = None,
        min_amount: Optional[float] = None,
        max_amount: Optional[float] = None,
        sort_by: str = "date",
        sort_order: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """List expenses with filters, sorting and pagination.

        sort_by: date | amount | category | merchant | id.  sort_order: asc | desc.
        Returns the page plus the total count and total amount for the whole filter.
        """
        if sort_by not in {"date", "amount", "category", "merchant", "id"}:
            raise ToolError("sort_by must be one of: date, amount, category, merchant, id")
        order = "ASC" if sort_order.lower() == "asc" else "DESC"
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with db() as (conn, user_id):
            where, params = build_where(
                user_id, start_date, end_date, category, merchant,
                payment_method, tag, min_amount, max_amount,
            )
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS t FROM expenses WHERE {where}",
                    params,
                )
                agg = cur.fetchone()
                cur.execute(
                    f"SELECT * FROM expenses WHERE {where} ORDER BY {sort_by} {order}, id DESC "
                    "LIMIT %s OFFSET %s",
                    [*params, limit, offset],
                )
                rows = cur.fetchall()
        return {
            "total_matching": agg["n"],
            "total_amount": r2(agg["t"]),
            "currency": CURRENCY,
            "returned": len(rows),
            "offset": offset,
            "expenses": [expense_dict(r) for r in rows],
        }

    @mcp.tool()
    def search_expenses(query: str, limit: int = 25) -> dict:
        """Full-text style search across description, merchant, category, subcategory and tags."""
        if not query.strip():
            raise ToolError("Query cannot be empty.")
        with db() as (conn, user_id):
            where, params = build_where(user_id, text=query)
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM expenses WHERE {where} ORDER BY date DESC, id DESC LIMIT %s",
                    [*params, max(1, min(int(limit), 200))],
                )
                rows = cur.fetchall()
        return {"query": query, "count": len(rows), "expenses": [expense_dict(r) for r in rows]}

    # ============================== ANALYTICS =============================== #
    _GROUPS = {
        "category": "category::text",
        "subcategory": "category::text || ' / ' || subcategory",
        "merchant": "CASE WHEN merchant = '' THEN '(none)' ELSE merchant END",
        "payment_method": "payment_method",
        "day": "TO_CHAR(date, 'YYYY-MM-DD')",
        "week": "TO_CHAR(date, 'IYYY-\"W\"IW')",
        "month": "TO_CHAR(date, 'YYYY-MM')",
        "year": "TO_CHAR(date, 'YYYY')",
        "weekday": "TO_CHAR(date, 'Dy')",
    }
    _TIME_GROUPS = {"day", "week", "month", "year"}

    @mcp.tool()
    def summarize_spending(
        group_by: str = "category",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        category: Optional[str] = None,
        merchant: Optional[str] = None,
        payment_method: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> dict:
        """Aggregate spending grouped by a dimension.

        group_by: category | subcategory | merchant | payment_method | day | week |
                  month | year | weekday
        Returns total, count, average and share-of-total for each group.
        """
        if group_by not in _GROUPS:
            raise ToolError(f"group_by must be one of: {', '.join(_GROUPS)}")
        order = "grp ASC" if group_by in _TIME_GROUPS else "total DESC"
        with db() as (conn, user_id):
            where, params = build_where(
                user_id, start_date, end_date, category, merchant, payment_method, tag
            )
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_GROUPS[group_by]} AS grp, SUM(amount) AS total, "
                    f"COUNT(*) AS n, AVG(amount) AS avg "
                    f"FROM expenses WHERE {where} GROUP BY grp ORDER BY {order}",
                    params,
                )
                rows = cur.fetchall()
        grand = sum(float(r["total"]) for r in rows) if rows else 0.0
        return {
            "group_by": group_by,
            "currency": CURRENCY,
            "grand_total": r2(grand),
            "transactions": sum(r["n"] for r in rows),
            "groups": [
                {
                    "group": str(r["grp"]),
                    "total": r2(r["total"]),
                    "count": r["n"],
                    "average": r2(r["avg"]),
                    "percent": round(100 * float(r["total"]) / grand, 1) if grand else 0,
                }
                for r in rows
            ],
        }

    @mcp.tool()
    def monthly_report(month: Optional[str] = None) -> dict:
        """Comprehensive report for a month (YYYY-MM, default current month): totals, category
        breakdown, top merchants, biggest expenses, comparison with the previous month,
        budget status and (for the current month) a month-end projection."""
        month, first, last = month_bounds(month)
        prev_month = add_months(date.fromisoformat(first), -1).strftime("%Y-%m")
        _, pfirst, plast = month_bounds(prev_month)
        with db() as (conn, user_id):
            cur_tot = period_total(conn, user_id, first, last)
            prev_tot = period_total(conn, user_id, pfirst, plast)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT category, SUM(amount) AS t, COUNT(*) AS n FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
                    "GROUP BY category ORDER BY t DESC",
                    (user_id, first, last),
                )
                by_cat = cur.fetchall()
                cur.execute(
                    "SELECT merchant, SUM(amount) AS t, COUNT(*) AS n FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
                    "AND merchant != '' GROUP BY merchant ORDER BY t DESC LIMIT 5",
                    (user_id, first, last),
                )
                merchants = cur.fetchall()
                cur.execute(
                    "SELECT * FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
                    "ORDER BY amount DESC LIMIT 5",
                    (user_id, first, last),
                )
                top = cur.fetchall()
                cur.execute(
                    "SELECT date, SUM(amount) AS t FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
                    "GROUP BY date ORDER BY t DESC LIMIT 1",
                    (user_id, first, last),
                )
                busiest = cur.fetchone()
            budgets = _budget_status(conn, user_id, month)

        today = date.today()
        days_in_month = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
        in_progress = first <= today.isoformat() <= last
        days_elapsed = today.day if in_progress else days_in_month
        daily_avg = cur_tot["total"] / days_elapsed if days_elapsed else 0
        change = cur_tot["total"] - prev_tot["total"]
        report = {
            "month": month,
            "currency": CURRENCY,
            "total": cur_tot["total"],
            "transactions": cur_tot["count"],
            "daily_average": r2(daily_avg),
            "average_transaction": r2(cur_tot["total"] / cur_tot["count"]) if cur_tot["count"] else 0,
            "vs_previous_month": {
                "month": prev_month,
                "previous_total": prev_tot["total"],
                "change": r2(change),
                "change_percent": round(100 * change / prev_tot["total"], 1) if prev_tot["total"] else None,
            },
            "by_category": [
                {
                    "category": str(r["category"]),
                    "total": r2(r["t"]),
                    "count": r["n"],
                    "percent": round(100 * float(r["t"]) / cur_tot["total"], 1) if cur_tot["total"] else 0,
                }
                for r in by_cat
            ],
            "top_merchants": [
                {"merchant": r["merchant"], "total": r2(r["t"]), "count": r["n"]}
                for r in merchants
            ],
            "largest_expenses": [expense_dict(r) for r in top],
            "highest_spend_day": {
                "date": pg.serialize_value(busiest["date"]),
                "total": r2(busiest["t"]),
            } if busiest else None,
            "budgets": budgets,
        }
        if in_progress:
            report["projected_month_end_total"] = r2(daily_avg * days_in_month)
            report["days_remaining"] = days_in_month - days_elapsed
        return report

    @mcp.tool()
    def spending_trends(months: int = 6) -> dict:
        """Month-by-month totals for the last N months (max 36) with month-over-month change
        and the top category in each month."""
        months = max(1, min(int(months), 36))
        start = add_months(date.today().replace(day=1), -(months - 1))
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT TO_CHAR(date, 'YYYY-MM') AS m, SUM(amount) AS t, COUNT(*) AS n "
                    "FROM expenses WHERE user_id = %s AND deleted_at IS NULL AND date >= %s "
                    "GROUP BY m",
                    (user_id, start.isoformat()),
                )
                totals = {r["m"]: (float(r["t"]), r["n"]) for r in cur.fetchall()}
                cur.execute(
                    "SELECT TO_CHAR(date, 'YYYY-MM') AS m, category::text AS category, SUM(amount) AS t "
                    "FROM expenses WHERE user_id = %s AND deleted_at IS NULL AND date >= %s "
                    "GROUP BY m, category ORDER BY m, t DESC",
                    (user_id, start.isoformat()),
                )
                tops: dict[str, tuple[str, float]] = {}
                for r in cur.fetchall():
                    tops.setdefault(r["m"], (r["category"], float(r["t"])))
        out, prev = [], None
        for i in range(months):
            key = add_months(start, i).strftime("%Y-%m")
            t, n = totals.get(key, (0.0, 0))
            item = {
                "month": key,
                "total": r2(t),
                "count": n,
                "top_category": tops[key][0] if key in tops else None,
            }
            if prev is not None:
                item["change_vs_prev"] = r2(t - prev)
                item["change_percent"] = round(100 * (t - prev) / prev, 1) if prev else None
            out.append(item)
            prev = t
        values = [m["total"] for m in out]
        return {
            "currency": CURRENCY,
            "months": out,
            "average_per_month": r2(statistics.mean(values)),
            "highest_month": max(out, key=lambda m: m["total"])["month"],
            "lowest_month": min(out, key=lambda m: m["total"])["month"],
        }

    @mcp.tool()
    def compare_periods(start1: str, end1: str, start2: str, end2: str) -> dict:
        """Compare two date ranges overall and per category (period 2 relative to period 1)."""
        s1, e1, s2, e2 = parse_date(start1), parse_date(end1), parse_date(start2), parse_date(end2)

        def by_cat(conn, user_id, s, e):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT category::text AS category, SUM(amount) AS t FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
                    "GROUP BY category",
                    (user_id, s, e),
                )
                return {r["category"]: float(r["t"]) for r in cur.fetchall()}

        with db() as (conn, user_id):
            t1, t2 = period_total(conn, user_id, s1, e1), period_total(conn, user_id, s2, e2)
            c1, c2 = by_cat(conn, user_id, s1, e1), by_cat(conn, user_id, s2, e2)
        cats = []
        for c in sorted(set(c1) | set(c2)):
            a, b = c1.get(c, 0.0), c2.get(c, 0.0)
            cats.append({
                "category": c,
                "period1": r2(a),
                "period2": r2(b),
                "change": r2(b - a),
                "change_percent": round(100 * (b - a) / a, 1) if a else None,
            })
        cats.sort(key=lambda x: abs(x["change"]), reverse=True)
        diff = t2["total"] - t1["total"]
        return {
            "currency": CURRENCY,
            "period1": {"start": s1, "end": e1, **t1},
            "period2": {"start": s2, "end": e2, **t2},
            "change": r2(diff),
            "change_percent": round(100 * diff / t1["total"], 1) if t1["total"] else None,
            "by_category": cats,
        }

    @mcp.tool()
    def detect_anomalies(days: int = 90, z_threshold: float = 2.0) -> dict:
        """Flag unusually large expenses (relative to each category's history) and possible
        duplicates (same date, amount and merchant) within the last N days."""
        since = (date.today() - timedelta(days=max(1, int(days)))).isoformat()
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date >= %s ORDER BY date",
                    (user_id, since),
                )
                rows = cur.fetchall()
        by_cat: dict[str, list] = {}
        for r in rows:
            by_cat.setdefault(str(r["category"]), []).append(r)

        outliers = []
        for _, items in by_cat.items():
            amounts = [float(i["amount"]) for i in items]
            if len(amounts) < 5:
                continue
            mean, sd = statistics.mean(amounts), statistics.pstdev(amounts)
            if sd == 0:
                continue
            for i in items:
                z = (float(i["amount"]) - mean) / sd
                if z >= z_threshold:
                    outliers.append({
                        **expense_dict(i),
                        "category_average": r2(mean),
                        "z_score": round(z, 2),
                    })
        outliers.sort(key=lambda x: x["z_score"], reverse=True)

        seen: dict[tuple, list] = {}
        for r in rows:
            d_str = pg.serialize_value(r["date"])
            seen.setdefault((d_str, r2(r["amount"]), r["merchant"].lower()), []).append(r["id"])
        dupes = [
            {"date": k[0], "amount": k[1], "merchant": k[2], "expense_ids": v}
            for k, v in seen.items()
            if len(v) > 1
        ]
        return {
            "window_days": days,
            "unusually_large": outliers[:25],
            "possible_duplicates": dupes[:25],
        }

    # =============================== BUDGETS ================================ #
    @mcp.tool()
    def set_budget(category: str, monthly_limit: float, alert_threshold: float = 0.8) -> dict:
        """Create or update a monthly budget. Use category 'overall' for a total budget.
        alert_threshold (0-1) is the fraction at which status becomes 'warning'."""
        limit = check_amount(monthly_limit)
        if not 0 < alert_threshold <= 1:
            raise ToolError("alert_threshold must be between 0 and 1.")
        key = (
            OVERALL_BUDGET
            if category.strip().lower() in {"overall", "total", "*", "all"}
            else norm_category(category)
        )
        with db() as (conn, user_id):
            if key != OVERALL_BUDGET:
                key = resolve_category(conn, user_id, key)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO budgets(user_id, category, monthly_limit, alert_threshold, created_at) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT(user_id, category) DO UPDATE SET "
                    "monthly_limit = EXCLUDED.monthly_limit, alert_threshold = EXCLUDED.alert_threshold",
                    (user_id, key, limit, alert_threshold, pg.utc_now()),
                )
        return {
            "message": "Budget saved",
            "category": "OVERALL" if key == OVERALL_BUDGET else key,
            "monthly_limit": limit,
            "alert_threshold": alert_threshold,
        }

    @mcp.tool()
    def list_budgets() -> dict:
        """List all configured budgets."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM budgets WHERE user_id = %s ORDER BY category", (user_id,))
                rows = cur.fetchall()
        return {
            "currency": CURRENCY,
            "budgets": [
                {
                    "category": "OVERALL" if str(r["category"]) == OVERALL_BUDGET else str(r["category"]),
                    "monthly_limit": r2(r["monthly_limit"]),
                    "alert_threshold": r["alert_threshold"],
                }
                for r in rows
            ],
        }

    @mcp.tool()
    def delete_budget(category: str) -> dict:
        """Delete a budget ('overall' for the total budget)."""
        key = (
            OVERALL_BUDGET
            if category.strip().lower() in {"overall", "total", "*", "all"}
            else category.strip()
        )
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM budgets WHERE user_id = %s AND category = %s",
                    (user_id, key),
                )
                if cur.rowcount == 0:
                    raise ToolError(f"No budget found for '{category}'.")
        return {"message": f"Budget for '{category}' deleted."}

    @mcp.tool()
    def budget_status(month: Optional[str] = None) -> dict:
        """Spent vs. limit for every budget in a month (YYYY-MM, default current), with
        warning/exceeded flags and month-end projections."""
        month, _, _ = month_bounds(month)
        with db() as (conn, user_id):
            return {"month": month, "currency": CURRENCY, "budgets": _budget_status(conn, user_id, month)}

    # =========================== RECURRING EXPENSES ========================= #
    @mcp.tool()
    def add_recurring_expense(
        name: str,
        amount: float,
        category: str,
        frequency: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        merchant: str = "",
        description: str = "",
        payment_method: str = "other",
        tags: Optional[list[str]] = None,
    ) -> dict:
        """Define a recurring expense (rent, Netflix, SIP...). Expenses are generated
        automatically when due (on first daily access or via process_recurring).

        frequency: daily | weekly | biweekly | monthly | quarterly | yearly
        start_date: first due date (default today). Past dates are back-filled.
        """
        if frequency not in FREQUENCIES:
            raise ToolError(f"frequency must be one of {FREQUENCIES}")
        start = parse_date(start_date)
        end = parse_date(end_date, default_today=False)
        if end and end < start:
            raise ToolError("end_date cannot be before start_date.")
        with db() as (conn, user_id):
            cat = resolve_category(conn, user_id, category)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO recurring(user_id, name, amount, category, merchant, description, "
                    "payment_method, tags, frequency, next_due, end_date, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (
                        user_id, name.strip(), check_amount(amount), cat, merchant.strip(),
                        description.strip(), payment_method.strip().lower(), tags_to_db(tags),
                        frequency, start, end, pg.utc_now(),
                    ),
                )
                rid = cur.fetchone()["id"]
            created = run_recurring(conn, user_id, date.today().isoformat())
        return {
            "message": "Recurring expense created",
            "recurring_id": rid,
            "first_due": start,
            "expenses_generated_now": len([c for c in created if c["recurring_id"] == rid]),
        }

    @mcp.tool()
    def list_recurring_expenses(include_inactive: bool = False) -> dict:
        """List recurring expense definitions and when each is next due."""
        with db() as (conn, user_id):
            sql = "SELECT * FROM recurring WHERE user_id = %s"
            if not include_inactive:
                sql += " AND active = TRUE"
            sql += " ORDER BY next_due"
            with conn.cursor() as cur:
                cur.execute(sql, (user_id,))
                rows = cur.fetchall()
        return {
            "currency": CURRENCY,
            "recurring": [
                {
                    **{k: pg.serialize_value(v) for k, v in r.items() if k != "user_id"},
                    "amount": r2(r["amount"]),
                    "tags": tags_from_db(r["tags"]),
                    "active": bool(r["active"]),
                }
                for r in rows
            ],
        }

    @mcp.tool()
    def set_recurring_active(recurring_id: int, active: bool) -> dict:
        """Pause (active=false) or resume (active=true) a recurring expense."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE recurring SET active = %s WHERE user_id = %s AND id = %s",
                    (bool(active), user_id, recurring_id),
                )
                if cur.rowcount == 0:
                    raise ToolError(f"Recurring expense {recurring_id} not found.")
        return {"message": f"Recurring expense {recurring_id} {'resumed' if active else 'paused'}."}

    @mcp.tool()
    def delete_recurring_expense(recurring_id: int) -> dict:
        """Delete a recurring definition. Already generated expenses are kept."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM recurring WHERE user_id = %s AND id = %s",
                    (user_id, recurring_id),
                )
                if cur.rowcount == 0:
                    raise ToolError(f"Recurring expense {recurring_id} not found.")
        return {"message": f"Recurring expense {recurring_id} deleted (generated expenses kept)."}

    @mcp.tool()
    def process_recurring(as_of: Optional[str] = None) -> dict:
        """Generate expenses for all recurring items due on or before `as_of` (default today)."""
        with db() as (conn, user_id):
            created = run_recurring(conn, user_id, parse_date(as_of))
        return {"created_count": len(created), "created": created}

    # ============================== CATEGORIES ============================== #
    @mcp.tool()
    def list_categories() -> dict:
        """All categories with transaction counts and lifetime totals."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT c.name::text AS name, COUNT(e.id) AS n, COALESCE(SUM(e.amount), 0) AS t "
                    "FROM categories c "
                    "LEFT JOIN expenses e ON e.user_id = c.user_id "
                    "AND e.category = c.name AND e.deleted_at IS NULL "
                    "WHERE c.user_id = %s "
                    "GROUP BY c.name ORDER BY t DESC, c.name",
                    (user_id,),
                )
                rows = cur.fetchall()
        return {
            "currency": CURRENCY,
            "categories": [
                {"name": r["name"], "transactions": r["n"], "total": r2(r["t"])}
                for r in rows
            ],
        }

    @mcp.tool()
    def add_category(name: str) -> dict:
        """Create a new category."""
        n = norm_category(name)
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM categories WHERE user_id = %s AND name = %s",
                    (user_id, n),
                )
                if cur.fetchone():
                    raise ToolError(f"Category '{n}' already exists.")
                cur.execute("SELECT name::text AS name FROM categories WHERE user_id = %s", (user_id,))
                existing = [r["name"] for r in cur.fetchall()]
                similar = difflib.get_close_matches(n, existing, n=3, cutoff=0.75)
                cur.execute(
                    "INSERT INTO categories(user_id, name, created_at) VALUES (%s, %s, %s)",
                    (user_id, n, pg.utc_now()),
                )
        out = {"message": f"Category '{n}' created."}
        if similar:
            out["warning"] = (
                f"Similar categories already exist: {', '.join(similar)}. "
                "Consider rename_category to merge."
            )
        return out

    @mcp.tool()
    def rename_category(old_name: str, new_name: str) -> dict:
        """Rename a category. If new_name already exists the two are merged
        (expenses, budgets and recurring items move to new_name)."""
        new = norm_category(new_name)
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name::text AS name FROM categories WHERE user_id = %s AND name = %s",
                    (user_id, old_name.strip()),
                )
                old_row = cur.fetchone()
                if not old_row:
                    raise ToolError(f"Category '{old_name}' not found.")
                old = old_row["name"]

                if old.lower() == new.lower():
                    cur.execute(
                        "UPDATE categories SET name = %s WHERE user_id = %s AND name = %s",
                        (new, user_id, old),
                    )
                    cur.execute(
                        "UPDATE recurring SET category = %s WHERE user_id = %s AND category = %s",
                        (new, user_id, old),
                    )
                    cur.execute(
                        "UPDATE budgets SET category = %s WHERE user_id = %s AND category = %s",
                        (new, user_id, old),
                    )
                    return {"message": f"Category renamed to '{new}'."}

                cur.execute(
                    "SELECT name::text AS name FROM categories WHERE user_id = %s AND name = %s",
                    (user_id, new),
                )
                exists = cur.fetchone()
                if exists:
                    target = exists["name"]
                    cur.execute(
                        "UPDATE expenses SET category = %s WHERE user_id = %s AND category = %s",
                        (target, user_id, old),
                    )
                    moved = cur.rowcount
                    cur.execute(
                        "UPDATE recurring SET category = %s WHERE user_id = %s AND category = %s",
                        (target, user_id, old),
                    )
                    cur.execute(
                        "UPDATE category_aliases SET category = %s "
                        "WHERE user_id = %s AND category = %s",
                        (target, user_id, old),
                    )
                    cur.execute(
                        "SELECT 1 FROM budgets WHERE user_id = %s AND category = %s",
                        (user_id, target),
                    )
                    if cur.fetchone():
                        cur.execute(
                            "DELETE FROM budgets WHERE user_id = %s AND category = %s",
                            (user_id, old),
                        )
                    else:
                        cur.execute(
                            "UPDATE budgets SET category = %s WHERE user_id = %s AND category = %s",
                            (target, user_id, old),
                        )
                    cur.execute(
                        "DELETE FROM categories WHERE user_id = %s AND name = %s",
                        (user_id, old),
                    )
                    return {"message": f"Merged '{old}' into '{target}'.", "expenses_moved": moved}

                cur.execute(
                    "UPDATE categories SET name = %s WHERE user_id = %s AND name = %s",
                    (new, user_id, old),
                )
                cur.execute(
                    "UPDATE recurring SET category = %s WHERE user_id = %s AND category = %s",
                    (new, user_id, old),
                )
                cur.execute(
                    "UPDATE budgets SET category = %s WHERE user_id = %s AND category = %s",
                    (new, user_id, old),
                )
        return {"message": f"Category '{old}' renamed to '{new}'."}

    # ======================== CATEGORY SAFETY TOOLS ========================= #
    @mcp.tool()
    def check_category(name: str) -> dict:
        """Preview how a category name would be handled WITHOUT saving anything:
        exact match, alias, typo correction, new category, or rejection (strict mode)."""
        notes: list = []
        with db() as (conn, user_id):
            try:
                used = resolve_category(conn, user_id, name, create=False, notes=notes)
            except ToolError as e:
                return {"input": name, "status": "rejected", "reason": str(e)}
        if not notes:
            return {"input": name, "status": "exact", "category": used}
        n = notes[0]
        return {"input": name, "status": n["method"], "category": n["used"], "note": n["message"]}

    @mcp.tool()
    def add_category_alias(alias: str, category: str) -> dict:
        """Teach the tracker a shortcut, e.g. alias 'zomato' -> category 'Food'."""
        a = re.sub(r"\s+", " ", alias.strip().lower())
        if not a or len(a) > 40:
            raise ToolError("Alias must be 1-40 characters.")
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name::text AS name FROM categories WHERE user_id = %s AND name = %s",
                    (user_id, category.strip()),
                )
                cat = cur.fetchone()
                if not cat:
                    raise ToolError(
                        f"Category '{category}' does not exist. Create it first with add_category."
                    )
                cur.execute(
                    "SELECT 1 FROM categories WHERE user_id = %s AND name = %s",
                    (user_id, a),
                )
                if cur.fetchone():
                    raise ToolError(f"'{a}' is already a category name, so it cannot be an alias.")
                cur.execute(
                    "INSERT INTO category_aliases(user_id, alias, category) VALUES (%s, %s, %s) "
                    "ON CONFLICT(user_id, alias) DO UPDATE SET category = EXCLUDED.category",
                    (user_id, a, cat["name"]),
                )
        return {"message": f"'{a}' now maps to '{cat['name']}'."}

    @mcp.tool()
    def list_category_aliases(category: Optional[str] = None) -> dict:
        """List alias -> category mappings (optionally for one category)."""
        with db() as (conn, user_id):
            sql = "SELECT alias::text AS alias, category::text AS category FROM category_aliases WHERE user_id = %s"
            params: list = [user_id]
            if category:
                sql += " AND category = %s"
                params.append(category.strip())
            sql += " ORDER BY category, alias"
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
        grouped: dict[str, list] = {}
        for r in rows:
            grouped.setdefault(r["category"], []).append(r["alias"])
        return {"category_mode": CATEGORY_MODE, "aliases": grouped}

    @mcp.tool()
    def delete_category_alias(alias: str) -> dict:
        """Remove an alias."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM category_aliases WHERE user_id = %s AND alias = %s",
                    (user_id, alias.strip().lower()),
                )
                if cur.rowcount == 0:
                    raise ToolError(f"Alias '{alias}' not found.")
        return {"message": f"Alias '{alias}' deleted."}

    # =========================== IMPORT / EXPORT ============================ #
    _CSV_FIELDS = [
        "id", "date", "amount", "category", "subcategory", "merchant",
        "description", "payment_method", "tags",
    ]

    @mcp.tool()
    def export_csv(
        filename: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        category: Optional[str] = None,
    ) -> dict:
        """Export (filtered) expenses as CSV text (max 5000 rows)."""
        name = Path(filename).name if filename else f"expenses-{datetime.now():%Y%m%d-%H%M%S}.csv"
        if not name.lower().endswith(".csv"):
            name += ".csv"
        with db() as (conn, user_id):
            where, params = build_where(user_id, start_date, end_date, category)
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM expenses WHERE {where} ORDER BY date, id", params)
                rows = cur.fetchall()
        if len(rows) > MAX_CSV_ROWS:
            raise ToolError(
                f"Too many rows ({len(rows)}) to return inline; narrow the date range (max {MAX_CSV_ROWS})."
            )
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=_CSV_FIELDS)
        w.writeheader()
        for r in rows:
            d = expense_dict(r)
            w.writerow({k: (",".join(d["tags"]) if k == "tags" else d.get(k, "")) for k in _CSV_FIELDS})
        return {"message": f"Exported {len(rows)} expenses", "filename": name, "csv": buf.getvalue()}

    @mcp.tool()
    def import_csv(
        csv_content: str,
        dry_run: bool = True,
        skip_duplicates: bool = True,
    ) -> dict:
        """Import expenses from CSV text (`csv_content`).
        Required columns: date, amount, category. Optional: description, merchant,
        payment_method, subcategory, tags (comma-separated).

        Defaults to dry_run=True so you can preview; call again with dry_run=False to save.
        """
        if not csv_content or not csv_content.strip():
            raise ToolError("Provide csv_content.")
        if len(csv_content.encode("utf-8")) > MAX_CSV_BYTES:
            raise ToolError("CSV too large (max ~2 MB). Split it into smaller imports.")

        imported, skipped, errors, notes = 0, 0, [], []
        reader = csv.DictReader(io.StringIO(csv_content))
        cols = {c.strip().lower() for c in (reader.fieldnames or [])}
        missing = {"date", "amount", "category"} - cols
        if missing:
            raise ToolError(f"CSV is missing required column(s): {', '.join(sorted(missing))}")

        with db() as (conn, user_id):
            for line, raw in enumerate(reader, start=2):
                if line - 1 > MAX_CSV_ROWS:
                    errors.append(f"line {line}: stopped, row limit of {MAX_CSV_ROWS} reached")
                    break
                row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
                try:
                    d = parse_date(row["date"])
                    amt = check_amount(row["amount"].replace(",", ""))
                    cat = resolve_category(conn, user_id, row["category"], create=not dry_run, notes=notes)
                    if skip_duplicates:
                        with conn.cursor() as cur:
                            cur.execute(
                                "SELECT 1 FROM expenses WHERE user_id = %s AND deleted_at IS NULL "
                                "AND date = %s AND amount = %s AND category = %s "
                                "AND merchant = %s AND description = %s",
                                (user_id, d, amt, cat, row.get("merchant", ""), row.get("description", "")),
                            )
                            if cur.fetchone():
                                skipped += 1
                                continue
                    if not dry_run:
                        insert_expense(
                            conn, user_id, amount=amt, category=cat, date_str=d,
                            description=row.get("description", ""),
                            merchant=row.get("merchant", ""),
                            payment_method=row.get("payment_method") or "other",
                            subcategory=row.get("subcategory", ""),
                            tags=row.get("tags", ""),
                        )
                    imported += 1
                except ToolError as e:
                    errors.append(f"line {line}: {e}")
        unique = {(n["input"], n["used"], n["method"]): n["message"] for n in notes}
        return {
            "dry_run": dry_run,
            "would_import" if dry_run else "imported": imported,
            "duplicates_skipped": skipped,
            "category_notes": list(unique.values())[:50],
            "error_count": len(errors),
            "errors": errors[:20],
        }

    @mcp.tool()
    def backup_database() -> dict:
        """Export a complete JSON snapshot of YOUR data (categories, aliases, budgets,
        recurring items, and all expenses including soft-deleted ones). Recommended
        periodically on Render Free PostgreSQL."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name::text AS name, created_at FROM categories "
                    "WHERE user_id = %s ORDER BY name",
                    (user_id,),
                )
                categories = [{k: pg.serialize_value(v) for k, v in r.items()} for r in cur.fetchall()]
                cur.execute(
                    "SELECT alias::text AS alias, category::text AS category FROM category_aliases "
                    "WHERE user_id = %s ORDER BY category, alias",
                    (user_id,),
                )
                aliases = [dict(r) for r in cur.fetchall()]
                cur.execute(
                    "SELECT * FROM expenses WHERE user_id = %s ORDER BY date, id",
                    (user_id,),
                )
                expenses = [
                    {k: pg.serialize_value(v) for k, v in r.items() if k != "user_id"}
                    for r in cur.fetchall()
                ]
                cur.execute(
                    "SELECT * FROM budgets WHERE user_id = %s ORDER BY category",
                    (user_id,),
                )
                budgets = [
                    {k: pg.serialize_value(v) for k, v in r.items() if k != "user_id"}
                    for r in cur.fetchall()
                ]
                cur.execute(
                    "SELECT * FROM recurring WHERE user_id = %s ORDER BY id",
                    (user_id,),
                )
                recurring = [
                    {k: pg.serialize_value(v) for k, v in r.items() if k != "user_id"}
                    for r in cur.fetchall()
                ]
        return {
            "exported_at": pg.utc_now().isoformat(timespec="seconds"),
            "currency": CURRENCY,
            "counts": {
                "categories": len(categories),
                "aliases": len(aliases),
                "expenses": len(expenses),
                "budgets": len(budgets),
                "recurring": len(recurring),
            },
            "snapshot": {
                "categories": categories,
                "category_aliases": aliases,
                "expenses": expenses,
                "budgets": budgets,
                "recurring": recurring,
            },
        }

    @mcp.tool()
    def database_info() -> dict:
        """Row counts and date range of your recorded expenses, plus the active category policy."""
        profile = auth.current_user_info()
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) AS n, MIN(date) AS first, MAX(date) AS last, "
                    "COALESCE(SUM(amount), 0) AS t FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL",
                    (user_id,),
                )
                e = cur.fetchone()
                cur.execute(
                    "SELECT COUNT(*) AS n FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NOT NULL",
                    (user_id,),
                )
                deleted = cur.fetchone()["n"]
                cur.execute("SELECT COUNT(*) AS n FROM categories WHERE user_id = %s", (user_id,))
                cats = cur.fetchone()["n"]
                cur.execute("SELECT COUNT(*) AS n FROM budgets WHERE user_id = %s", (user_id,))
                buds = cur.fetchone()["n"]
                cur.execute(
                    "SELECT COUNT(*) AS n FROM recurring WHERE user_id = %s AND active = TRUE",
                    (user_id,),
                )
                rec = cur.fetchone()["n"]
        return {
            "user": profile["user_id"],
            "email": profile["email"],
            "name": profile["name"],
            "backend": "postgresql",
            "currency": CURRENCY,
            "category_mode": CATEGORY_MODE,
            "expenses": e["n"],
            "deleted_expenses": deleted,
            "first_expense_date": pg.serialize_value(e["first"]),
            "last_expense_date": pg.serialize_value(e["last"]),
            "lifetime_total": r2(e["t"]),
            "categories": cats,
            "budgets": buds,
            "active_recurring": rec,
        }

    # ============================== RESOURCES =============================== #
    @mcp.resource("expense://categories")
    def categories_resource() -> str:
        """JSON list of all category names."""
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name::text AS name FROM categories WHERE user_id = %s ORDER BY name",
                    (user_id,),
                )
                return json.dumps([r["name"] for r in cur.fetchall()])

    @mcp.resource("expense://summary/{month}")
    def month_summary_resource(month: str) -> str:
        """JSON category totals for a month (YYYY-MM)."""
        month, first, last = month_bounds(month)
        with db() as (conn, user_id):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT category::text AS category, SUM(amount) AS t FROM expenses "
                    "WHERE user_id = %s AND deleted_at IS NULL AND date BETWEEN %s AND %s "
                    "GROUP BY category ORDER BY t DESC",
                    (user_id, first, last),
                )
                rows = cur.fetchall()
        return json.dumps({
            "month": month,
            "currency": CURRENCY,
            "total": r2(sum(float(r["t"]) for r in rows)),
            "by_category": {r["category"]: r2(r["t"]) for r in rows},
        }, indent=2)

    @mcp.resource("expense://schema")
    def schema_resource() -> str:
        """The PostgreSQL schema used by this server."""
        return pg.SCHEMA

    # =============================== PROMPTS ================================ #
    @mcp.prompt()
    def monthly_review(month: str = "") -> str:
        """Guided monthly spending review."""
        m = month or date.today().strftime("%Y-%m")
        return (
            f"Review my spending for {m}. Call monthly_report and budget_status, then: "
            "1) summarize total spend and how it compares to last month, "
            "2) point out the top 3 categories and any budget warnings or overspending, "
            "3) run detect_anomalies and mention anything suspicious, "
            "4) suggest 3 concrete, realistic ways to save money next month."
        )

    @mcp.prompt()
    def quick_log(text: str) -> str:
        """Turn a natural-language note into logged expenses."""
        return (
            "Extract every expense from the text below and log them with add_expense "
            "(or add_expenses_bulk for several). Infer category, merchant and date when "
            "obvious; ask me only if the amount is unclear. Confirm what you saved.\n\n"
            f"Text: {text}"
        )


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Expense Tracker Remote MCP Server (PostgreSQL + Google OAuth)")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "streamable-http"],
        default=os.environ.get("MCP_TRANSPORT", "http").lower(),
    )
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--path", default="/mcp", help="HTTP path of the MCP endpoint")
    parser.add_argument(
        "--create-key",
        metavar="USER",
        help="generate a local API key for USER (for EXPENSE_AUTH_MODE=apikey testing)",
    )
    args = parser.parse_args()

    if args.create_key:
        user = args.create_key.strip().lower()
        if user == "local" or not auth.USER_RE.match(user):
            sys.exit("USER must be 1-40 chars of a-z, 0-9, _ or - (and not 'local').")
        token = "exp_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        print(f"\nUser:       {user}")
        print(f"API key:    {token}      <- give this to the user; it is NOT stored anywhere")
        print(f"Env entry:  {user}:{digest}")
        print("\nSet EXPENSE_AUTH_MODE=apikey and add the env entry to EXPENSE_API_KEYS.")
        return

    # Fail fast if DATABASE_URL or OAuth config is missing before accepting traffic.
    pg.get_database_url()
    mcp = _build_mcp(args.transport)
    register_components(mcp)

    if args.transport == "stdio":
        mcp.run()
        return

    log.info(
        "Serving on http://%s:%s%s (category mode: %s, currency: %s)",
        args.host, args.port, args.path, CATEGORY_MODE, CURRENCY,
    )
    try:
        mcp.run(transport="http", host=args.host, port=args.port, path=args.path)
    finally:
        pg.close_pool()


if __name__ == "__main__":
    _cli()
