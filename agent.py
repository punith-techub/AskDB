import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from croniter import croniter
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from db_connectors import BaseConnector, QueryExecutionResult, validate_readonly_sql


class ExplanationPart(BaseModel):
    token: str = Field(description="The exact clause, regex token, or cron field")
    meaning: str = Field(description="Simple, plain-English explanation of what this part does")


class SQLTestCase(BaseModel):
    setup_sql: str = Field(
        description="SQLite-compatible CREATE TABLE and INSERT INTO statements with realistic dummy rows (used only when no live DB is connected)"
    )


class RegexTestCase(BaseModel):
    should_match: list[str] = Field(description="3-5 sample strings that MUST match the regex")
    should_not_match: list[str] = Field(description="3-5 sample strings that MUST NOT match the regex")


class CronTestCase(BaseModel):
    summary: str = Field(description="One-line plain-English summary of when this cron runs")


class PostgRESTFilter(BaseModel):
    column: str
    operator: Literal["eq", "neq", "gt", "gte", "lt", "lte", "like", "ilike", "is", "in"]
    value: str


class PostgRESTPlan(BaseModel):
    table: str
    select: str = "*"
    filters: list[PostgRESTFilter] = Field(default_factory=list)
    order: Optional[str] = None
    limit: int = 100


class AgentOutput(BaseModel):
    mode: Literal["sql", "regex", "cron"]
    code: str = Field(description="The exact SQL query, Regex pattern, or 5-field Cron expression")
    dialect_or_flavor: str = Field(description="e.g. 'PostgreSQL (Supabase)', 'MySQL', 'Python Regex', or 'Standard 5-field Cron'")
    explanation: list[ExplanationPart]
    postgrest_plan: Optional[PostgRESTPlan] = None
    sql_test: Optional[SQLTestCase] = None
    regex_test: Optional[RegexTestCase] = None
    cron_test: Optional[CronTestCase] = None
    notes: str = Field(default="", description="Edge-case tips or assumptions")


class KPIItem(BaseModel):
    label: str = Field(description="Short metric name, e.g. 'Total Users'")
    value: str = Field(description="Formatted metric value, e.g. '15' or '$2,444'")


class ChartConfig(BaseModel):
    type: Literal["bar", "line", "doughnut"]
    title: str
    labels: list[str]
    values: list[float]
    dataset_label: str = "Value"


class DataInsights(BaseModel):
    summary: str = Field(description="Clear, friendly 2-4 sentence answer citing real numbers and names from the data")
    kpis: list[KPIItem] = Field(default_factory=list, description="Up to 4 key metric cards summarizing the findings")
    follow_up_suggestions: list[str] = Field(description="3 short, useful follow-up questions")
    chart: Optional[ChartConfig] = None


class FinishPayload(BaseModel):
    summary: str = Field(description="Clear, direct answer in simple everyday English using real numbers from the queries")
    kpis: list[KPIItem] = Field(default_factory=list, description="0 to 4 short key stats (e.g. label='Indian Users', value='5')")
    primary_query_index: int = Field(default=0, description="0-based index of the executed query whose rows best represent the main Results table")
    explanation: list[ExplanationPart] = Field(description="Part-by-part plain-English explanation of the primary SQL query")
    follow_up_suggestions: list[str] = Field(description="3 short, practical follow-up questions")
    chart: Optional[ChartConfig] = None
    notes: str = Field(default="")


class AgentStepAction(BaseModel):
    action: Literal["run_sql", "inspect_column", "finish"]
    purpose: str = Field(description="Short 4-8 word reason for this step in simple words")
    sql: Optional[str] = Field(default=None, description="Read-only SELECT/WITH SQL query when action='run_sql'")
    postgrest_plan: Optional[PostgRESTPlan] = Field(default=None, description="Optional direct Supabase PostgREST plan for simple single-table queries")
    inspect_table: Optional[str] = Field(default=None, description="Table name when action='inspect_column'")
    inspect_column: Optional[str] = Field(default=None, description="Column name when action='inspect_column'")
    finish_payload: Optional[FinishPayload] = Field(default=None, description="Required when action='finish'")


class TraceStep(BaseModel):
    step: str
    status: Literal["ok", "warn", "fixed", "error"]
    detail: str


class VerificationResult(BaseModel):
    verified: bool
    verifier: str
    details: dict[str, Any]
    error: Optional[str] = None


class TranslatorResponse(BaseModel):
    result: AgentOutput
    verification: VerificationResult
    insights: Optional[DataInsights] = None
    trace: list[TraceStep] = Field(default_factory=list)
    attempts: int
    model_used: str = ""


SANDBOX_SYSTEM_PROMPT = """You are an accurate engineering assistant.
Convert plain English into SQL (SQLite), Regex (Python re), or Cron (5-field), explain every part in simple words, and provide a test case.
- Mode = "sql": write SQLite-compatible SELECT/WITH query in `code` + dummy `CREATE TABLE` / `INSERT INTO` in `sql_test.setup_sql`.
- Mode = "regex": raw Python `re` pattern in `code` (no `/.../`), plus `regex_test.should_match` and `should_not_match`.
- Mode = "cron": standard 5-field cron in `code` + `cron_test.summary`.
Return ONLY valid JSON matching the schema."""


MULTI_STEP_SYSTEM_PROMPT = """You are an autonomous AI Data Analyst investigating a REAL live database.
You work step-by-step using tools (`run_sql`, `inspect_column`, `finish`) until you have 100% accurate, verified facts from the real database.

HOW TO BE ACCURATE AND MULTIPLE STEPS AHEAD:
1. Check the schema & column examples first! Never invent table or column names.
   - If `country` has examples `('IN', 'US', 'UK')` and the user asks for "India", filter with `'IN'`, NOT `'India'`.
   - If you aren't sure what values a column holds (e.g. status, plan, category, country), use `action="inspect_column"` FIRST or if a query unexpectedly returns 0 rows!
2. Use `action="run_sql"` (read-only `SELECT` or `WITH` only):
   - For simple questions ("list all users from india"), 1 clean query is enough — then call `action="finish"` on the next step!
   - For analytical/comparison/health questions ("compare India vs US", "find anomalies", "give me a business summary"), run 2-3 targeted queries (e.g., totals/breakdowns + details) before calling `action="finish"`.
   - When connected to Supabase and the query is a simple single-table filter/sort (no JOIN, no GROUP BY, no aggregates), you may also set `postgrest_plan` for fast direct execution. For JOINs or aggregations, leave `postgrest_plan` null and write ANSI/SQLite-compatible SQL.
3. When you have enough real data, call `action="finish"` with `finish_payload`:
   - `summary`: clear, simple, everyday English answer citing real numbers and names from your queries.
   - `kpis`: 2-4 crisp key metrics if helpful (e.g. `Total Users: 15`), or empty for simple list lookups.
   - `primary_query_index`: index (0, 1, ...) of the `run_sql` query whose table rows should be shown in the Results table.
   - `chart`: include a bar/line/doughnut chart when the data compares categories or trends (2+ points).
   - `follow_up_suggestions`: 3 smart next questions.

Return ONLY valid JSON matching the schema."""


# Tracks temporarily exhausted or unavailable (provider, key_hint, model) -> unblock timestamp
_MODEL_COOLDOWN: dict[tuple[str, str, str], float] = {}


def _load_env_keys() -> dict[str, str]:
    env_path = Path(__file__).parent / ".env"
    if env_path.exists():
        load_dotenv(dotenv_path=env_path, override=True)
    return {
        "gemini_1": os.getenv("GEMINI_API_KEY", "").strip(),
        "gemini_2": os.getenv("GEMINI_API_KEY_2", "").strip(),
        "openai": os.getenv("OPENAI_API_KEY", "").strip(),
        "openai_base": os.getenv("OPENAI_BASE_URL", "").strip(),
        "priority": os.getenv("LLM_PRIORITY", "gemini,openai").strip().lower(),
    }


def _is_retryable_llm_error(exc: Exception) -> tuple[bool, int]:
    """Return (should_failover, cooldown_seconds)."""
    s = str(exc).upper()
    if "404" in s or "NOT_FOUND" in s or "NO LONGER AVAILABLE" in s:
        return True, 3600
    if any(k in s for k in ("429", "503", "500", "RESOURCE_EXHAUSTED", "QUOTA", "RATE_LIMIT", "UNAVAILABLE", "OVERLOADED", "TIMEOUT")):
        return True, 60
    if "401" in s or "403" in s or "API_KEY_INVALID" in s or "INVALID_API_KEY" in s:
        return True, 300
    return False, 0


def _build_llm_candidates(keys: dict[str, str]) -> list[dict[str, str]]:
    gemini_keys = [k for k in (keys["gemini_1"], keys["gemini_2"]) if k]
    primary_gemini = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    gemini_models = list(
        dict.fromkeys(
            [
                primary_gemini,
                "gemini-2.5-flash",
                "gemini-3.5-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-2.5-pro",
            ]
        )
    )

    gemini_candidates = [
        {"provider": "gemini", "api_key": gk, "model": gm, "key_label": f"gemini#{i+1}"}
        for i, gk in enumerate(gemini_keys)
        for gm in gemini_models
    ]

    openai_candidates: list[dict[str, str]] = []
    if keys["openai"]:
        primary_oai = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()
        oai_models = [primary_oai] if keys["openai_base"] else list(dict.fromkeys([primary_oai, "gpt-4o-mini", "gpt-4o"]))
        openai_candidates = [
            {
                "provider": "openai",
                "api_key": keys["openai"],
                "base_url": keys["openai_base"],
                "model": om,
                "key_label": "openai",
            }
            for om in oai_models
        ]

    if keys["priority"].startswith("openai"):
        return openai_candidates + gemini_candidates
    return gemini_candidates + openai_candidates


def _call_structured_llm(
    system_prompt: str,
    messages: list[dict[str, str]],
    schema_cls: type[BaseModel],
    temperature: float = 0.1,
    trace_log: Optional[list[TraceStep]] = None,
) -> tuple[str, str]:
    """Call LLMs with automatic multi-model & multi-provider failover preserving full message context."""
    keys = _load_env_keys()
    candidates = _build_llm_candidates(keys)
    if not candidates:
        raise RuntimeError(
            "No LLM API key configured. Set GEMINI_API_KEY, GEMINI_API_KEY_2, or OPENAI_API_KEY in .env."
        )

    now = time.time()
    # Put non-cooled-down candidates first; keep cooled-down ones as last resort if all are in cooldown
    ready = [c for c in candidates if _MODEL_COOLDOWN.get((c["provider"], c["key_label"], c["model"]), 0) <= now]
    ordered = ready if ready else candidates

    errors: list[str] = []
    failover_triggered = False

    for idx, cand in enumerate(ordered):
        prov = cand["provider"]
        model = cand["model"]
        ck = (prov, cand["key_label"], model)
        try:
            if prov == "gemini":
                from google import genai
                from google.genai import types

                client = genai.Client(api_key=cand["api_key"])
                prompt_text = "\n\n".join(f"{m['role'].upper()}:\n{m['content']}" for m in messages)
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt_text,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                        temperature=temperature,
                    ),
                )
                text_out = resp.text
            else:
                from openai import OpenAI

                base_url = cand.get("base_url") or None
                client = OpenAI(api_key=cand["api_key"], base_url=base_url)
                schema_hint = json.dumps(schema_cls.model_json_schema(), indent=2)
                full_messages = [
                    {"role": "system", "content": system_prompt + f"\n\nJSON Schema:\n{schema_hint}"},
                    *messages,
                ]
                resp = client.chat.completions.create(
                    model=model,
                    messages=full_messages,
                    response_format={"type": "json_object"},
                    temperature=temperature,
                )
                text_out = resp.choices[0].message.content

            if failover_triggered and trace_log is not None:
                trace_log.append(
                    TraceStep(
                        step="Model failover",
                        status="fixed",
                        detail=f"Primary exhausted; seamlessly continued with {prov}/{model} (zero context lost).",
                    )
                )
            return text_out, f"{prov}:{model}"

        except Exception as exc:
            should_failover, cooldown = _is_retryable_llm_error(exc)
            errors.append(f"{prov}/{model}: {str(exc)[:140]}")
            if should_failover and idx < len(ordered) - 1:
                _MODEL_COOLDOWN[ck] = time.time() + cooldown
                failover_triggered = True
                continue
            if idx < len(ordered) - 1:
                failover_triggered = True
                continue
            raise RuntimeError("All configured LLM models failed: " + " | ".join(errors[-3:]))

    raise RuntimeError("All configured LLM models failed.")


def _strip_json_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned


def _verify_sql_sandbox(code: str, setup_sql: Optional[str]) -> VerificationResult:
    if not setup_sql:
        return VerificationResult(verified=False, verifier="Sample SQLite", details={}, error="Missing setup_sql.")
    ok, err = validate_readonly_sql(code)
    if not ok:
        return VerificationResult(verified=False, verifier="Sample SQLite", details={}, error=err)
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(setup_sql)
        cur = conn.execute(code)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        rows = [list(r) for r in cur.fetchmany(50)]
        return VerificationResult(
            verified=True,
            verifier="Sample SQLite",
            details={"columns": columns, "rows": rows, "row_count": len(rows), "is_live": False},
        )
    except Exception as exc:
        return VerificationResult(verified=False, verifier="Sample SQLite", details={}, error=str(exc))
    finally:
        conn.close()


def _execute_live_sql(
    sql: str,
    postgrest_plan: Optional[PostgRESTPlan],
    connector: BaseConnector,
) -> tuple[bool, Optional[QueryExecutionResult], Optional[str], str]:
    ok, err = validate_readonly_sql(sql)
    if not ok:
        return False, None, f"Safety guardrail blocked query: {err}", connector.dialect

    sql_upper = sql.upper()
    has_complex_sql = any(
        kw in sql_upper
        for kw in [" JOIN ", " GROUP BY ", " HAVING ", " UNION ", "COUNT(", "SUM(", "AVG(", "MIN(", "MAX(", "WITH "]
    )
    try:
        if connector.kind == "supabase" and postgrest_plan is not None and not has_complex_sql:
            res = connector.execute_postgrest(postgrest_plan.model_dump())
            return True, res, None, "Supabase REST"
        res = connector.execute_sql(sql, limit=200)
        return True, res, None, connector.dialect
    except Exception as exc:
        return False, None, str(exc), connector.dialect


def _verify_regex(pattern: str, regex_test: Optional[RegexTestCase]) -> VerificationResult:
    if not regex_test:
        return VerificationResult(verified=False, verifier="Python re", details={}, error="Missing regex_test cases.")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return VerificationResult(verified=False, verifier="Python re", details={}, error=f"Invalid regex: {exc}")

    match_results = []
    failures = []
    for s in regex_test.should_match:
        m = compiled.search(s)
        ok = m is not None
        match_results.append(
            {
                "input": s,
                "expected": True,
                "actual": ok,
                "matched_text": m.group(0) if m else None,
                "span": list(m.span()) if m else None,
            }
        )
        if not ok:
            failures.append(f"Expected '{s}' to match, but it did not.")

    for s in regex_test.should_not_match:
        m = compiled.search(s)
        ok = m is None
        match_results.append(
            {
                "input": s,
                "expected": False,
                "actual": not ok,
                "matched_text": m.group(0) if m else None,
                "span": list(m.span()) if m else None,
            }
        )
        if not ok:
            failures.append(f"Expected '{s}' NOT to match, but it matched '{m.group(0)}'.")

    if failures:
        return VerificationResult(verified=False, verifier="Python re", details={"cases": match_results}, error=" | ".join(failures))
    return VerificationResult(verified=True, verifier="Python re", details={"cases": match_results})


def _verify_cron(expression: str) -> VerificationResult:
    parts = expression.strip().split()
    if len(parts) != 5:
        return VerificationResult(verified=False, verifier="Cron validator", details={}, error=f"Expected 5 fields, got {len(parts)}.")
    try:
        base = datetime.now(timezone.utc)
        itr = croniter(expression, base)
        next_runs = [itr.get_next(datetime).strftime("%Y-%m-%d %H:%M UTC") for _ in range(5)]
        return VerificationResult(verified=True, verifier="Cron validator", details={"next_runs": next_runs})
    except Exception as exc:
        return VerificationResult(verified=False, verifier="Cron validator", details={}, error=f"Invalid cron: {exc}")


def _run_live_investigation(
    query: str,
    connector: BaseConnector,
    history: Optional[list[dict[str, str]]] = None,
    max_steps: int = 5,
) -> TranslatorResponse:
    if not connector.tables:
        connector.introspect()
    schema_text = connector.schema_summary_text()

    trace: list[TraceStep] = [
        TraceStep(
            step="Connected",
            status="ok",
            detail=f"Read {len(connector.tables)} tables from {connector.name}.",
        )
    ]

    messages: list[dict[str, str]] = []
    if history:
        for turn in history[-4:]:
            q = turn.get("query", "").strip()
            c = turn.get("code", "").strip()
            if q and c:
                messages.append({"role": "user", "content": q})
                messages.append({"role": "assistant", "content": f"Ran SQL:\n{c}"})

    messages.append(
        {
            "role": "user",
            "content": f"LIVE DATABASE SCHEMA:\n{schema_text}\n\nQuestion:\n{query}",
        }
    )

    executed_queries: list[dict[str, Any]] = []
    final_payload: Optional[FinishPayload] = None
    steps_taken = 0
    last_model_used = ""

    for step_idx in range(1, max_steps + 1):
        steps_taken = step_idx
        # On the final step, strongly nudge finish if we already have query results
        if step_idx == max_steps and executed_queries:
            messages.append(
                {
                    "role": "user",
                    "content": "You have reached the final step. Call action='finish' now using the query results you already gathered.",
                }
            )

        raw, last_model_used = _call_structured_llm(
            MULTI_STEP_SYSTEM_PROMPT, messages, AgentStepAction, temperature=0.1, trace_log=trace
        )
        cleaned = _strip_json_fences(raw)
        action_obj = AgentStepAction.model_validate_json(cleaned)
        messages.append({"role": "assistant", "content": cleaned})

        if action_obj.action == "inspect_column" and action_obj.inspect_table and action_obj.inspect_column:
            try:
                vals = connector.get_distinct_values(action_obj.inspect_table, action_obj.inspect_column)
                trace.append(
                    TraceStep(
                        step=f"Checked {action_obj.inspect_table}.{action_obj.inspect_column}",
                        status="ok",
                        detail=f"Found {len(vals)} distinct values: {', '.join(f'{v!r} ({cnt})' for v, cnt in vals[:6])}",
                    )
                )
                messages.append(
                    {
                        "role": "user",
                        "content": f"Column values for {action_obj.inspect_table}.{action_obj.inspect_column}: {json.dumps(vals, default=str)}",
                    }
                )
            except Exception as exc:
                trace.append(TraceStep(step="Column check failed", status="warn", detail=str(exc)))
                messages.append({"role": "user", "content": f"Column inspect failed: {exc}"})
            continue

        if action_obj.action == "run_sql" and action_obj.sql:
            ok, res, err, engine_name = _execute_live_sql(action_obj.sql, action_obj.postgrest_plan, connector)
            if ok and res is not None:
                q_idx = len(executed_queries)
                executed_queries.append(
                    {
                        "sql": action_obj.sql,
                        "res": res,
                        "engine": engine_name,
                        "purpose": action_obj.purpose,
                    }
                )
                trace.append(
                    TraceStep(
                        step=action_obj.purpose or f"Query #{q_idx + 1}",
                        status="ok",
                        detail=f"Got {res.row_count} rows in {res.latency_ms}ms.",
                    )
                )
                obs = {
                    "query_index": q_idx,
                    "row_count": res.row_count,
                    "columns": res.columns,
                    "sample_rows": res.rows[:25],
                }
                hint = ""
                if res.row_count == 0 and "WHERE" in action_obj.sql.upper():
                    hint = " Note: 0 rows matched! Consider checking column values with inspect_column if a filter value might use a different code or casing."
                messages.append(
                    {
                        "role": "user",
                        "content": f"Query #{q_idx} succeeded:{hint}\n{json.dumps(obs, default=str)}",
                    }
                )
            else:
                trace.append(TraceStep(step="Query error — retrying", status="warn", detail=err or "Failed"))
                messages.append(
                    {
                        "role": "user",
                        "content": f"Query failed with error: {err}\nFix the SQL or inspect the schema and try again.",
                    }
                )
            continue

        if action_obj.action == "finish" and action_obj.finish_payload is not None:
            final_payload = action_obj.finish_payload
            break

        # Guard against finish without any executed query yet
        if action_obj.action == "finish" and not executed_queries:
            messages.append({"role": "user", "content": "Run at least one SQL query (`action='run_sql'`) before finishing."})

    # Fallback if loop ended without finish_payload
    if final_payload is None:
        if executed_queries:
            last_q = executed_queries[-1]
            final_payload = FinishPayload(
                summary=f"Ran {len(executed_queries)} query(s). Showing {last_q['res'].row_count} rows.",
                kpis=[],
                primary_query_index=len(executed_queries) - 1,
                explanation=[ExplanationPart(token="SELECT", meaning="Fetched matching rows from your database.")],
                follow_up_suggestions=["Show a summary grouped by category", "Count total rows", "Show newest records"],
            )
        else:
            raise RuntimeError("Could not execute a valid query against this database.")

    idx = max(0, min(final_payload.primary_query_index, len(executed_queries) - 1)) if executed_queries else 0
    primary = executed_queries[idx]
    res: QueryExecutionResult = primary["res"]

    trace.append(TraceStep(step="Done", status="ok", detail=f"Prepared answer from {len(executed_queries)} query(s)."))

    output = AgentOutput(
        mode="sql",
        code=primary["sql"],
        dialect_or_flavor=primary["engine"],
        explanation=final_payload.explanation,
        notes=final_payload.notes,
    )
    verification = VerificationResult(
        verified=True,
        verifier=primary["engine"],
        details={
            "columns": res.columns,
            "rows": res.rows,
            "row_count": res.row_count,
            "total_count": res.total_count,
            "latency_ms": res.latency_ms,
            "source_note": res.source_note,
            "is_live": True,
        },
    )
    insights = DataInsights(
        summary=final_payload.summary,
        kpis=final_payload.kpis[:4],
        follow_up_suggestions=final_payload.follow_up_suggestions[:3],
        chart=final_payload.chart,
    )
    return TranslatorResponse(
        result=output,
        verification=verification,
        insights=insights,
        trace=trace,
        attempts=steps_taken,
        model_used=last_model_used,
    )


def audit_database(connector: BaseConnector) -> TranslatorResponse:
    """One-click database health scan and executive summary."""
    return _run_live_investigation(
        query=(
            "Do a quick multi-step scan of my database: check row counts, key breakdowns "
            "(such as plans, countries, statuses, or active vs inactive), and highlight any "
            "interesting patterns or anomalies (e.g. users with zero orders, refunds, top spenders)."
        ),
        connector=connector,
        max_steps=5,
    )


def translate_and_verify(
    query: str,
    mode_hint: str = "auto",
    connector: Optional[BaseConnector] = None,
    history: Optional[list[dict[str, str]]] = None,
    max_retries: int = 2,
) -> TranslatorResponse:
    # Route live database queries to the multi-step autonomous investigation loop
    use_live_db = connector is not None and (mode_hint in {"auto", "sql"})
    if use_live_db and mode_hint == "auto":
        q_lower = query.lower()
        if any(kw in q_lower for kw in ["regex", "regular expression", "cron", "cronjob"]):
            use_live_db = False

    if use_live_db and connector is not None:
        return _run_live_investigation(query=query, connector=connector, history=history)

    # Sandbox / Regex / Cron path
    trace: list[TraceStep] = []
    mode_instruction = (
        f"Requested mode: {mode_hint.upper()}."
        if mode_hint in {"sql", "regex", "cron"}
        else "Auto-detect whether this is SQL, Regex, or Cron."
    )
    messages: list[dict[str, str]] = [{"role": "user", "content": f"{mode_instruction}\n\nUser request:\n{query}"}]

    last_output: Optional[AgentOutput] = None
    last_verification: Optional[VerificationResult] = None
    last_model_used = ""

    for attempt in range(1, max_retries + 2):
        raw, last_model_used = _call_structured_llm(
            SANDBOX_SYSTEM_PROMPT, messages, AgentOutput, temperature=0.1, trace_log=trace
        )
        cleaned = _strip_json_fences(raw)
        output = AgentOutput.model_validate_json(cleaned)

        if output.mode == "sql":
            verification = _verify_sql_sandbox(output.code, output.sql_test.setup_sql if output.sql_test else None)
        elif output.mode == "regex":
            verification = _verify_regex(output.code, output.regex_test)
        else:
            verification = _verify_cron(output.code)

        last_output = output
        last_verification = verification

        if verification.verified:
            trace.append(
                TraceStep(
                    step="Tested & working" if attempt == 1 else f"Fixed on attempt {attempt}",
                    status="ok" if attempt == 1 else "fixed",
                    detail=f"Verified with {verification.verifier}.",
                )
            )
            break

        trace.append(TraceStep(step=f"Attempt {attempt} issue", status="warn", detail=verification.error or "Failed"))
        messages.append({"role": "assistant", "content": cleaned})
        messages.append(
            {
                "role": "user",
                "content": f"Verification failed ({verification.verifier}): {verification.error}\nFix it and return valid JSON.",
            }
        )

    assert last_output is not None and last_verification is not None
    return TranslatorResponse(
        result=last_output,
        verification=last_verification,
        trace=trace,
        attempts=attempt,
        model_used=last_model_used,
    )
