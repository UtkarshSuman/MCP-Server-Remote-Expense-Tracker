# Expense Tracker Remote MCP Server

A multi-tenant remote **Model Context Protocol (MCP)** server built with **FastMCP**, **PostgreSQL**, and **Google OAuth 2.1**. Designed to deploy on **Render** and connect directly to **ChatGPT**, **Claude**, and **Gemini**.

## Architecture

| File | Responsibility |
| :--- | :--- |
| `main.py` | FastMCP server, all expense/budget/analytics/recurring/category/CSV tools, resources, prompts, skills wiring, `/health`, CLI entrypoint |
| `skills/` | Server-hosted MCP Skills (`SKILL.md`): `receipt-logging`, `monthly-audit`, `csv-migration` served via `SkillsDirectoryProvider` (`fastmcp>=4.2.0`) |
| `db.py` | Multi-tenant PostgreSQL connection pool (`psycopg3`), idempotent schema bootstrap, per-user default seeding |
| `auth.py` | Google OAuth 2.1 proxy (`GoogleProvider`) with PKCE, RFC 9728 metadata & CIMD (open multi-user by default; optional `ALLOWED_USERS`). Also supports `EXPENSE_AUTH_MODE=apikey` for local HTTP tests |
| `Dockerfile` | Production container image for Render |
| `render.yaml` | Render Blueprint provisioning the free Web Service + free PostgreSQL database |

Every table is scoped by `user_id` (`google:<sub>`), so multiple Google users share one PostgreSQL database with complete data isolation.

> **Render Free Tier Notes**
> - **Free PostgreSQL** expires **30 days** after creation (+14-day grace period). Use `backup_database` periodically, and before day 30 either upgrade the DB on Render or swap `DATABASE_URL` to a non-expiring free Postgres host (e.g. Neon or Supabase)—zero code changes needed.
> - **Free Web Service** sleeps after 15 minutes idle (~30–60s cold start). Keep `JWT_SIGNING_KEY` set so restarts don't invalidate OAuth sessions.

---

## 1. Create Google OAuth Credentials

1. Open [Google Cloud Console](https://console.cloud.google.com/) → **APIs & Services** → **Credentials**.
2. Configure the **OAuth consent screen** (External, add `openid` and `userinfo.email` scopes).
3. Create **OAuth client ID** → Application type: **Web application**.
4. Copy the **Client ID** and **Client Secret**.
5. *(After Render assigns your URL in step 2)* add this **Authorized redirect URI**:
   ```
   https://<your-service>.onrender.com/auth/callback
   ```

---

## 2. Deploy to Render

### Option A: Blueprint (recommended)
1. Push this repo to GitHub.
2. In Render Dashboard → **New** → **Blueprint** → select your repo.
   (If `render.yaml` is inside `expense-tracker-remoteMCPserver/`, move it to the repo root or create the services manually below.)
3. Fill in the prompted secrets:
   - `BASE_URL` = `https://<your-service>.onrender.com`
   - `GOOGLE_CLIENT_ID`
   - `GOOGLE_CLIENT_SECRET`
   - `ALLOWED_USERS` = leave blank for **open multi-user**
4. `DATABASE_URL` and `JWT_SIGNING_KEY` are wired automatically.

### Option B: Manual setup
1. Create a **PostgreSQL** database (`Plan: Free`). Copy its **Internal Database URL**.
2. Create a **Web Service** (`Runtime: Docker`, `Root Directory: expense-tracker-remoteMCPserver`, `Health Check Path: /health`, `Plan: Free`).
3. Add the environment variables from `.env.example`.

Verify deployment:
```bash
curl -i https://<your-service>.onrender.com/health
# -> 200 OK: ok

curl -i -X POST https://<your-service>.onrender.com/mcp
# -> 401 Unauthorized (with WWW-Authenticate header pointing to RFC 9728 metadata)
```

---

## 3. Connect AI Clients

Your remote MCP endpoint is:
```
https://<your-service>.onrender.com/mcp
```

- **ChatGPT:** Settings → Connectors / Apps (Developer Mode) → Add custom connector → paste URL → select OAuth → sign in with Google.
- **Claude (claude.ai):** Settings / Customize → Connectors → Add custom connector → paste URL → complete Google sign-in.
- **Claude Code:**
  ```bash
  claude mcp add --transport http expense-tracker https://<your-service>.onrender.com/mcp
  ```
- **Gemini (CLI / Remote MCP):** Add an HTTP MCP server entry pointing to `https://<your-service>.onrender.com/mcp` in `~/.gemini/settings.json`; Gemini handles OAuth 2.1 discovery and Google sign-in automatically.

---

## 4. Local Development

```bash
# Install dependencies (from expense-tracker-remoteMCPserver/)
uv sync

# Copy and fill .env
cp .env.example .env

# Run with Google OAuth (or set EXPENSE_AUTH_MODE=apikey for quick curl tests)
uv run python main.py --transport http --port 8000
```

To generate a local test API key (when `EXPENSE_AUTH_MODE=apikey`):
```bash
uv run python main.py --create-key alice
```
