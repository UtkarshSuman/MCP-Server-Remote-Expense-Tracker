---
name: csv-migration
description: Safely import expenses from CSV text using a mandatory dry-run preview, duplicate and error review, user confirmation, and final atomic import with category-safety reporting.
---

# Safe CSV Expense Import

Use this skill whenever the user wants to import bank statements, spreadsheet exports, or raw CSV text into the expense tracker.

## Workflow

1. **Validate required columns**
   - Ensure the CSV contains `date`, `amount`, and `category`.
   - Optional columns: `description`, `merchant`, `payment_method`, `subcategory`, `tags` (comma-separated).
   - Respect server limits (max ~2 MB / 5,000 rows per call). If larger, split into batches before importing.

2. **Always run a dry-run preview first**
   - Call `import_csv(csv_content=..., dry_run=True, skip_duplicates=True)`.
   - Never call `dry_run=False` without previewing first.

3. **Report the preview clearly**
   - Show:
     - `would_import` count
     - `duplicates_skipped` count
     - Any `category_notes` (aliases, typo fixes, or new categories that would be created)
     - `error_count` and sample `errors`

4. **Handle issues before committing**
   - If there are parsing errors or unexpected new categories, explain them and ask the user whether to fix the CSV, add category aliases (`add_category_alias`), or proceed with valid rows only.

5. **Commit only after confirmation**
   - Once the user confirms, call `import_csv(csv_content=..., dry_run=False, skip_duplicates=True)`.
   - Report the final `imported`, `duplicates_skipped`, and `error_count` totals, and suggest calling `backup_database()` if it was a large import.
