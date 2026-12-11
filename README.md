# AI Live Data & Engineering Agent

A multi-step, self-verifying AI agent & data workbench. Connect **any live database** or dataset, inspect schemas in real time, translate messy English into verified queries/expressions, view interactive charts, and get executive AI insights.

## Capabilities
- **Supabase Live Connector:** Paste your Supabase URL + Anon Key (or Service Role Key) to auto-discover all tables, columns, primary/foreign keys, and live row counts via PostgREST OpenAPI. Supports both direct PostgREST queries and automatic live-mirroring into in-memory SQLite for complex `JOIN` / `GROUP BY` SQL queries.
- **Universal SQL Databases:** Connect **PostgreSQL**, **MySQL**, or **SQLite** via connection URI with automatic schema introspection and strict `sqlparse` read-only (`SELECT` / `WITH` / `EXPLAIN`) safety guardrails.
- **Instant File Datasets:** Upload `.csv`, `.json`, or `.db`/`.sqlite` files to query them immediately with SQL.
- **Multi-Step Agent & Auto-Charting:** Displays the live reasoning trace (`Schema Introspection` → `Query Generation` → `Live Verification` → `Self-Correction` → `Data Insight Synthesis`), generates Chart.js visualizations, and suggests follow-up questions.
- **Sandbox SQL / Regex / Cron:** Works even without a database connected—runs SQL in an in-memory SQLite sandbox, tests Regex with highlighted match spans, and validates Cron schedules with `croniter`.

## Local Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Add GEMINI_API_KEY or OPENAI_API_KEY in .env
uvicorn app:app --reload
```

Open `http://127.0.0.1:8000`.

## Deploy to Render (Free Tier)

1. Push this folder to a GitHub repository.
2. Go to [Render Dashboard](https://dashboard.render.com/) → **New +** → **Web Service** → connect your repo.
3. Render auto-detects `render.yaml`, or set:
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
4. Add `GEMINI_API_KEY` (or `OPENAI_API_KEY`) under **Environment Variables** and deploy.
