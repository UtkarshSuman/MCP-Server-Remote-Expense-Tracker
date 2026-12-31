---
name: monthly-audit
description: Run a comprehensive monthly financial audit covering spending totals, month-over-month comparisons, budget status, anomalies, duplicates, and actionable savings recommendations.
---

# Monthly Financial Audit

Use this skill when the user asks for a monthly review, spending audit, financial check-in, or advice on where their money went.

## Workflow

1. **Gather core metrics**
   - Determine the target month in `YYYY-MM` format (default to the current month).
   - Call `monthly_report(month=...)` for totals, category breakdown, top merchants, largest expenses, month-over-month delta, and month-end projection.
   - Call `budget_status(month=...)` if you need detailed budget status across all limits.

2. **Check for unusual activity and duplicates**
   - Call `detect_anomalies(days=90, z_threshold=2.0)` (or adjust `days` if auditing an older period).
   - Highlight any `unusually_large` expenses with their category average and z-score.
   - Flag any `possible_duplicates` with their `expense_ids` and offer to soft-delete confirmed duplicates with `delete_expense`.

3. **Spot multi-month patterns**
   - When helpful, call `spending_trends(months=6)` to identify whether spending is trending up or down and which category consistently drives spend.

4. **Present a crisp, actionable summary**
   - **Headline:** Total spent, transaction count, daily average, and comparison vs. the previous month (plus month-end projection if the month is in progress).
   - **Top 3 categories & merchants:** Include amount and share of total.
   - **Budget alerts:** Call out any `exceeded` or `warning` budgets and whether spending is `on_track`.
   - **Anomalies & duplicates:** Summarize anything suspicious with IDs.
   - **3 concrete next steps:** Practical, specific ways to reduce spend next month based on the actual numbers.
