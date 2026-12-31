---
name: receipt-logging
description: Parse natural-language notes, bank SMS alerts, UPI notifications, or multi-item receipts and log expenses accurately with category safety and budget checks.
---

# Receipt & Quick Expense Logging

Use this skill whenever the user describes one or more purchases, pastes a bank/card/UPI alert, or shares a receipt to record expenses.

## Workflow

1. **Extract every distinct expense**
   - Identify `amount` (positive number), `category`, `merchant`, `date` (`YYYY-MM-DD`, `'today'`, or `'yesterday'`), `payment_method` (e.g., `upi`, `card`, `cash`, `bank_transfer`), `description`, and optional `tags` / `subcategory`.
   - Default `date` to `'today'` only when no date is specified.
   - If the **amount is missing or ambiguous**, ask the user to clarify before saving anything.

2. **Check unfamiliar categories first**
   - Call `check_category(name)` for any category you are unsure about to see whether it maps via exact match, alias, fuzzy typo correction, or would be newly created/rejected.
   - Prefer existing categories and known aliases over inventing new ones.

3. **Save atomically**
   - For **1 expense**, call `add_expense`.
   - For **2 or more expenses**, call `add_expenses_bulk` so all items succeed or none are saved.

4. **Report category notes clearly**
   - Whenever a tool response includes `category_note` or `category_notes`, explicitly tell the user what happened (e.g., aliased, fuzzy-matched, created, or fell back to `Other`).

5. **Budget sanity check for notable spending**
   - After logging a large purchase or batch of expenses, call `budget_status()` for the current month.
   - Alert the user only if any relevant category or `OVERALL` budget is in `warning` or `exceeded` status, showing remaining amount and month-end projection.
