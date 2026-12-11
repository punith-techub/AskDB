import csv
import io
import json
import os
import re
import sqlite3
import ssl
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx
import sqlparse
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine


FORBIDDEN_SQL_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "TRUNCATE",
    "CREATE",
    "REPLACE",
    "GRANT",
    "REVOKE",
    "ATTACH",
    "DETACH",
    "COPY",
    "EXEC",
    "EXECUTE",
    "CALL",
    "MERGE",
    "UPSERT",
    "VACUUM",
    "PRAGMA",
}


def validate_readonly_sql(sql: str) -> tuple[bool, Optional[str]]:
    """Ensure SQL is a single read-only SELECT / WITH / EXPLAIN statement."""
    cleaned = sql.strip()
    if not cleaned:
        return False, "SQL query is empty."

    statements = [s for s in sqlparse.parse(cleaned) if s.tokens and not all(t.is_whitespace for t in s.tokens)]
    if len(statements) != 1:
        return False, f"Expected exactly 1 SQL statement for safety, got {len(statements)}."

    stmt = statements[0]
    first_kw = None
    for token in stmt.flatten():
        if token.is_whitespace or token.ttype in sqlparse.tokens.Comment:
            continue
        if token.ttype in (sqlparse.tokens.Keyword, sqlparse.tokens.Keyword.DML, sqlparse.tokens.Keyword.DDL, sqlparse.tokens.Keyword.CTE):
            val = token.value.upper()
            if first_kw is None:
                first_kw = val
                if first_kw not in {"SELECT", "WITH", "EXPLAIN"}:
                    return False, f"Only read-only SELECT/WITH/EXPLAIN queries are allowed (got {first_kw})."
            elif val in FORBIDDEN_SQL_KEYWORDS:
                return False, f"Forbidden SQL keyword detected: {val}. Read-only mode blocks mutations."

    if first_kw is None:
        return False, "Could not identify a valid SELECT statement."
    return True, None


@dataclass
class ColumnInfo:
    name: str
    data_type: str
    nullable: bool = True
    primary_key: bool = False
    foreign_key: Optional[str] = None
    examples: list[str] = field(default_factory=list)


@dataclass
class TableInfo:
    name: str
    columns: list[ColumnInfo] = field(default_factory=list)
    row_count: Optional[int] = None


@dataclass
class QueryExecutionResult:
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    total_count: Optional[int] = None
    latency_ms: float = 0.0
    source_note: str = ""
    executed_query: str = ""


def _populate_examples(cols: list[ColumnInfo], sample_columns: list[str], sample_rows: list[list[Any]]) -> None:
    if not sample_columns or not sample_rows:
        return
    col_idx = {name: i for i, name in enumerate(sample_columns)}
    for c in cols:
        if any(s in c.name.lower() for s in ("password", "secret", "token", "hash", "key")):
            continue
        idx = col_idx.get(c.name)
        if idx is None:
            continue
        seen: list[str] = []
        for row in sample_rows:
            val = row[idx] if idx < len(row) else None
            if val is not None and not isinstance(val, (dict, list)):
                s_val = str(val)
                if len(s_val) <= 32 and s_val not in seen:
                    seen.append(s_val)
                if len(seen) >= 5:
                    break
        c.examples = seen


class BaseConnector:
    conn_id: str
    name: str
    kind: str  # "supabase" | "postgres" | "mysql" | "sqlite" | "file"
    dialect: str
    tables: list[TableInfo]

    def introspect(self) -> list[TableInfo]:
        raise NotImplementedError

    def preview_table(self, table: str, limit: int = 10) -> QueryExecutionResult:
        raise NotImplementedError

    def execute_sql(self, sql: str, limit: int = 200) -> QueryExecutionResult:
        raise NotImplementedError

    def get_distinct_values(self, table: str, column: str, limit: int = 25) -> list[tuple[Any, int]]:
        valid_table = next((t for t in self.tables if t.name == table), None)
        if not valid_table or column not in {c.name for c in valid_table.columns}:
            raise ValueError(f"Unknown table/column: {table}.{column}")
        q_tbl = f"`{table}`" if self.kind == "mysql" else f'"{table}"'
        q_col = f"`{column}`" if self.kind == "mysql" else f'"{column}"'
        res = self.execute_sql(
            f"SELECT {q_col} AS value, COUNT(*) AS cnt FROM {q_tbl} GROUP BY {q_col} ORDER BY cnt DESC LIMIT {int(limit)}",
            limit=limit,
        )
        return [(r[0], r[1]) for r in res.rows]

    def schema_summary_text(self) -> str:
        lines = [f"Database Type: {self.dialect} ({self.name})"]
        if not self.tables:
            lines.append("No tables discovered (check permissions / RLS / connection).")
            return "\n".join(lines)
        for t in self.tables:
            rc = f" (~{t.row_count} rows)" if t.row_count is not None else ""
            lines.append(f"\nTable `{t.name}`{rc}:")
            for c in t.columns:
                flags = []
                if c.primary_key:
                    flags.append("PK")
                if c.foreign_key:
                    flags.append(f"FK->{c.foreign_key}")
                flag_str = f" [{', '.join(flags)}]" if flags else ""
                ex_str = f" (examples: {', '.join(repr(v) for v in c.examples)})" if c.examples else ""
                lines.append(f"  - {c.name}: {c.data_type}{flag_str}{ex_str}")
        return "\n".join(lines)


COMMON_TABLE_PROBES = [
    "users",
    "orders",
    "profiles",
    "customers",
    "products",
    "items",
    "posts",
    "comments",
    "accounts",
    "payments",
    "invoices",
    "subscriptions",
    "tasks",
    "events",
    "sessions",
]


def _infer_type_from_value(val: Any) -> str:
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int):
        return "integer"
    if isinstance(val, float):
        return "numeric"
    if isinstance(val, str):
        if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", val):
            return "timestamptz"
        return "text"
    if isinstance(val, (dict, list)):
        return "jsonb"
    return "text"


class SupabaseConnector(BaseConnector):
    def __init__(self, conn_id: str, name: str, url: str, api_key: str, table_hints: Optional[list[str]] = None):
        self.conn_id = conn_id
        self.name = name
        self.kind = "supabase"
        self.dialect = "PostgreSQL (Supabase Live)"
        raw_url = url.strip().rstrip("/")
        if raw_url and "://" not in raw_url and "." not in raw_url:
            raw_url = f"https://{raw_url}.supabase.co"
        elif raw_url and "://" not in raw_url:
            raw_url = f"https://{raw_url}"
        self.url = raw_url
        self.api_key = api_key.strip()
        self.table_hints = [t.strip() for t in (table_hints or []) if t.strip()]
        self.tables: list[TableInfo] = []
        self.discovery_note: str = ""

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        h = {
            "apikey": self.api_key,
            "Accept": "application/json",
        }
        # Legacy Supabase anon/service keys are JWTs (eyJ...); newer sb_publishable_ keys are not JWTs
        if self.api_key.startswith("eyJ"):
            h["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            h.update(extra)
        return h

    def add_table_hint(self, table_name: str) -> None:
        t = table_name.strip()
        if t and t not in self.table_hints:
            self.table_hints.append(t)

    def _probe_table_schema(self, client: httpx.Client, table_name: str) -> Optional[TableInfo]:
        try:
            r = client.get(
                f"{self.url}/rest/v1/{table_name}?select=*&limit=12",
                headers=self._headers({"Prefer": "count=exact"}),
            )
            if r.status_code >= 400:
                return None
            data = r.json()
            total_count = None
            cr = r.headers.get("content-range", "")
            if "/" in cr and cr.split("/")[-1].isdigit():
                total_count = int(cr.split("/")[-1])

            cols: list[ColumnInfo] = []
            if isinstance(data, list) and data:
                sample = data[0]
                for col_name, val in sample.items():
                    inferred_val = val
                    if inferred_val is None:
                        for row in data[1:]:
                            if row.get(col_name) is not None:
                                inferred_val = row.get(col_name)
                                break
                    examples: list[str] = []
                    if not any(s in col_name.lower() for s in ("password", "secret", "token", "hash", "key")):
                        seen: list[str] = []
                        for row in data:
                            rv = row.get(col_name)
                            if rv is not None and not isinstance(rv, (dict, list)):
                                s_val = str(rv)
                                if len(s_val) <= 32 and s_val not in seen:
                                    seen.append(s_val)
                                if len(seen) >= 5:
                                    break
                        examples = seen
                    cols.append(
                        ColumnInfo(
                            name=col_name,
                            data_type=_infer_type_from_value(inferred_val),
                            primary_key=(col_name == "id"),
                            examples=examples,
                        )
                    )
            return TableInfo(name=table_name, columns=cols, row_count=total_count)
        except Exception:
            return None

    def introspect(self) -> list[TableInfo]:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                f"{self.url}/rest/v1/",
                headers=self._headers({"Accept": "application/openapi+json"}),
            )

            # Newer Supabase publishable keys block /rest/v1/ OpenAPI; fall back to live table probing
            if resp.status_code == 401 and "Secret API key required" in resp.text:
                candidates = list(dict.fromkeys([*self.table_hints, *COMMON_TABLE_PROBES]))
                probed: list[TableInfo] = []
                for tname in candidates:
                    info = self._probe_table_schema(client, tname)
                    if info is not None:
                        probed.append(info)
                if not probed:
                    raise RuntimeError(
                        "Connected with publishable key, but no accessible tables were found. "
                        "Check your RLS SELECT policies or enter your table names manually."
                    )
                self.tables = sorted(probed, key=lambda x: x.name)
                self.discovery_note = (
                    "Publishable key mode: Supabase restricts /rest/v1/ OpenAPI listing, "
                    "so tables were discovered via live probing."
                )
                return self.tables

            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Supabase connection failed ({resp.status_code}): {resp.text[:300]}"
                )
            spec = resp.json()

        definitions = spec.get("definitions") or spec.get("components", {}).get("schemas", {})
        tables: list[TableInfo] = []
        for table_name, schema_def in definitions.items():
            if not isinstance(schema_def, dict):
                continue
            props = schema_def.get("properties", {})
            required_cols = set(schema_def.get("required", []))
            cols: list[ColumnInfo] = []
            for col_name, col_meta in props.items():
                desc = col_meta.get("description", "") or ""
                is_pk = "<pk/>" in desc or "Primary Key" in desc
                fk_match = re.search(r"<fk table='([^']+)' column='([^']+)'", desc)
                fk = f"{fk_match.group(1)}.{fk_match.group(2)}" if fk_match else None
                dtype = col_meta.get("format") or col_meta.get("type") or "text"
                cols.append(
                    ColumnInfo(
                        name=col_name,
                        data_type=dtype,
                        nullable=col_name not in required_cols,
                        primary_key=is_pk,
                        foreign_key=fk,
                    )
                )
            tables.append(TableInfo(name=table_name, columns=cols))

        with httpx.Client(timeout=8.0) as client:
            for t in tables[:15]:
                try:
                    r = client.get(
                        f"{self.url}/rest/v1/{t.name}?select=*&limit=1",
                        headers=self._headers({"Prefer": "count=exact"}),
                    )
                    cr = r.headers.get("content-range", "")
                    if "/" in cr:
                        total = cr.split("/")[-1]
                        if total.isdigit():
                            t.row_count = int(total)
                except Exception:
                    pass

        self.tables = sorted(tables, key=lambda x: x.name)
        return self.tables

    def _fetch_table_rows(
        self,
        table: str,
        select: str = "*",
        filters: Optional[list[tuple[str, str]]] = None,
        order: Optional[str] = None,
        limit: int = 200,
    ) -> QueryExecutionResult:
        t0 = time.perf_counter()
        params: list[tuple[str, str]] = [("select", select), ("limit", str(min(limit, 500)))]
        if filters:
            params.extend(filters)
        if order:
            params.append(("order", order))

        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                f"{self.url}/rest/v1/{table}",
                params=params,
                headers=self._headers({"Prefer": "count=exact"}),
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Supabase query error ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()

        latency = round((time.perf_counter() - t0) * 1000, 1)
        total_count = None
        cr = resp.headers.get("content-range", "")
        if "/" in cr and cr.split("/")[-1].isdigit():
            total_count = int(cr.split("/")[-1])

        if not isinstance(data, list) or not data:
            table_meta = next((t for t in self.tables if t.name == table), None)
            cols = [c.name for c in table_meta.columns] if table_meta else []
            note = (
                "0 rows returned (check Supabase RLS policies for this table)."
                if (table_meta and (table_meta.row_count or 0) == 0)
                else ""
            )
            return QueryExecutionResult(
                columns=cols,
                rows=[],
                row_count=0,
                total_count=total_count,
                latency_ms=latency,
                source_note=note,
                executed_query=str(resp.url),
            )

        cols = list(data[0].keys())
        rows = [[row.get(c) for c in cols] for row in data]
        return QueryExecutionResult(
            columns=cols,
            rows=rows,
            row_count=len(rows),
            total_count=total_count,
            latency_ms=latency,
            executed_query=str(resp.url),
        )

    def preview_table(self, table: str, limit: int = 10) -> QueryExecutionResult:
        return self._fetch_table_rows(table=table, limit=limit)

    def execute_postgrest(self, plan: dict[str, Any]) -> QueryExecutionResult:
        table = plan["table"]
        select = plan.get("select") or "*"
        order = plan.get("order") or None
        limit = int(plan.get("limit") or 100)
        filters: list[tuple[str, str]] = []
        for f in plan.get("filters") or []:
            col = f.get("column")
            op = f.get("operator", "eq")
            val = f.get("value", "")
            if col:
                filters.append((col, f"{op}.{val}"))
        return self._fetch_table_rows(table=table, select=select, filters=filters, order=order, limit=limit)

    def execute_sql(self, sql: str, limit: int = 200) -> QueryExecutionResult:
        """Mirror referenced Supabase tables (real-time REST fetch) into in-memory SQLite and execute full ANSI SQL (JOINs, GROUP BY, etc.)."""
        ok, err = validate_readonly_sql(sql)
        if not ok:
            raise ValueError(err)

        t0 = time.perf_counter()
        sql_lower = sql.lower()
        referenced = [
            t.name
            for t in self.tables
            if re.search(rf"\b{re.escape(t.name.lower())}\b", sql_lower)
        ]
        if not referenced:
            referenced = [t.name for t in self.tables[:5]]

        mem = sqlite3.connect(":memory:")
        synced_info: list[str] = []
        try:
            for tbl in referenced[:6]:
                res = self._fetch_table_rows(tbl, limit=500)
                t_meta = next((t for t in self.tables if t.name == tbl), None)
                cols = res.columns or ([c.name for c in t_meta.columns] if t_meta else [])
                if not cols:
                    continue
                col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
                mem.execute(f'CREATE TABLE "{tbl}" ({col_defs})')
                if res.rows:
                    placeholders = ", ".join("?" for _ in cols)
                    clean_rows = [
                        [json.dumps(v) if isinstance(v, (dict, list)) else v for v in r]
                        for r in res.rows
                    ]
                    mem.executemany(f'INSERT INTO "{tbl}" VALUES ({placeholders})', clean_rows)
                synced_info.append(f"{tbl} ({res.row_count} rows)")

            cur = mem.execute(sql)
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [list(r) for r in cur.fetchmany(limit)]
            latency = round((time.perf_counter() - t0) * 1000, 1)
            return QueryExecutionResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                latency_ms=latency,
                executed_query=sql,
            )
        finally:
            mem.close()


class SQLAlchemyConnector(BaseConnector):
    def __init__(self, conn_id: str, name: str, connection_url: str):
        self.conn_id = conn_id
        self.name = name
        self.raw_url = connection_url.strip()
        self.tables: list[TableInfo] = []

        normalized_url, connect_args, kind, dialect = self._normalize_url(self.raw_url)
        self.kind = kind
        self.dialect = dialect
        self.engine: Engine = create_engine(
            normalized_url,
            connect_args=connect_args,
            pool_pre_ping=True,
        )

    @staticmethod
    def _normalize_url(url: str) -> tuple[str, dict[str, Any], str, str]:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        connect_args: dict[str, Any] = {}

        if scheme in {"postgres", "postgresql", "postgresql+psycopg2", "postgresql+psycopg"}:
            qs = parse_qs(parsed.query)
            sslmode = qs.pop("sslmode", [None])[0]
            if sslmode and sslmode.lower() in {"require", "verify-ca", "verify-full"}:
                connect_args["ssl_context"] = ssl.create_default_context()
            new_query = urlencode({k: v[0] for k, v in qs.items()})
            clean = urlunparse(parsed._replace(scheme="postgresql+pg8000", query=new_query))
            return clean, connect_args, "postgres", "PostgreSQL"

        if scheme in {"mysql", "mysql+mysqldb"}:
            clean = urlunparse(parsed._replace(scheme="mysql+pymysql"))
            return clean, connect_args, "mysql", "MySQL"

        if scheme.startswith("sqlite"):
            return url, {"check_same_thread": False}, "sqlite", "SQLite"

        return url, connect_args, "sql", scheme

    def introspect(self) -> list[TableInfo]:
        insp = inspect(self.engine)
        tables: list[TableInfo] = []
        table_names = insp.get_table_names()

        with self.engine.connect() as conn:
            for tname in table_names:
                pk_cols = set(insp.get_pk_constraint(tname).get("constrained_columns", []) or [])
                fk_map: dict[str, str] = {}
                for fk in insp.get_foreign_keys(tname):
                    ref_table = fk.get("referred_table")
                    ref_cols = fk.get("referred_columns") or []
                    for i, lc in enumerate(fk.get("constrained_columns") or []):
                        rc = ref_cols[i] if i < len(ref_cols) else ""
                        fk_map[lc] = f"{ref_table}.{rc}"

                cols: list[ColumnInfo] = []
                for c in insp.get_columns(tname):
                    cname = c["name"]
                    cols.append(
                        ColumnInfo(
                            name=cname,
                            data_type=str(c["type"]),
                            nullable=bool(c.get("nullable", True)),
                            primary_key=cname in pk_cols,
                            foreign_key=fk_map.get(cname),
                        )
                    )

                row_count = None
                try:
                    quoted = f'"{tname}"' if self.kind != "mysql" else f"`{tname}`"
                    row_count = conn.execute(text(f"SELECT COUNT(*) FROM {quoted}")).scalar()
                    sample_res = conn.execute(text(f"SELECT * FROM {quoted} LIMIT 12"))
                    _populate_examples(cols, list(sample_res.keys()), [list(r) for r in sample_res.fetchall()])
                except Exception:
                    pass

                tables.append(TableInfo(name=tname, columns=cols, row_count=row_count))

        self.tables = sorted(tables, key=lambda x: x.name)
        return self.tables

    def preview_table(self, table: str, limit: int = 10) -> QueryExecutionResult:
        if table not in {t.name for t in self.tables}:
            raise ValueError(f"Unknown table: {table}")
        quoted = f'"{table}"' if self.kind != "mysql" else f"`{table}`"
        return self.execute_sql(f"SELECT * FROM {quoted} LIMIT {int(limit)}", limit=limit)

    def execute_sql(self, sql: str, limit: int = 200) -> QueryExecutionResult:
        ok, err = validate_readonly_sql(sql)
        if not ok:
            raise ValueError(err)
        t0 = time.perf_counter()
        with self.engine.connect() as conn:
            res = conn.execute(text(sql))
            columns = list(res.keys())
            rows = [list(r) for r in res.fetchmany(limit)]
        latency = round((time.perf_counter() - t0) * 1000, 1)
        return QueryExecutionResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            latency_ms=latency,
            executed_query=sql,
        )


class FileSQLiteConnector(BaseConnector):
    """Loads uploaded .csv, .json, or .sqlite/.db files into an instant queryable SQLite database."""

    def __init__(self, conn_id: str, name: str, filename: str, content: bytes):
        self.conn_id = conn_id
        self.name = name
        self.kind = "file"
        self.dialect = "SQLite (Uploaded Dataset)"
        self.tables: list[TableInfo] = []
        self._temp_file: Optional[str] = None

        ext = os.path.splitext(filename)[1].lower()
        if ext in {".db", ".sqlite", ".sqlite3"}:
            fd, path = tempfile.mkstemp(suffix=ext)
            os.close(fd)
            with open(path, "wb") as f:
                f.write(content)
            self._temp_file = path
            self.conn = sqlite3.connect(path, check_same_thread=False)
        else:
            self.conn = sqlite3.connect(":memory:", check_same_thread=False)
            table_name = re.sub(r"[^a-zA-Z0-9_]", "_", os.path.splitext(filename)[0]).strip("_") or "dataset"
            if ext == ".csv":
                self._load_csv(table_name, content)
            elif ext == ".json":
                self._load_json(table_name, content)
            else:
                raise ValueError("Unsupported file type. Upload .csv, .json, .db, or .sqlite")

    def _load_csv(self, table_name: str, content: bytes) -> None:
        text_data = content.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text_data))
        rows = list(reader)
        if not reader.fieldnames:
            raise ValueError("CSV file has no header columns.")
        cols = [c.strip() or f"col_{i}" for i, c in enumerate(reader.fieldnames)]
        col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
        self.conn.execute(f'CREATE TABLE "{table_name}" ({col_defs})')
        if rows:
            placeholders = ", ".join("?" for _ in cols)
            values = [[r.get(orig) for orig in reader.fieldnames] for r in rows]
            self.conn.executemany(f'INSERT INTO "{table_name}" VALUES ({placeholders})', values)
            self.conn.commit()

    def _load_json(self, table_name: str, content: bytes) -> None:
        parsed = json.loads(content.decode("utf-8-sig"))
        if isinstance(parsed, dict):
            for v in parsed.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    parsed = v
                    break
            else:
                parsed = [parsed]
        if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
            raise ValueError("JSON must be an array of objects or an object containing an array of objects.")

        cols = list(dict.fromkeys(k for item in parsed[:50] if isinstance(item, dict) for k in item.keys()))
        col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
        self.conn.execute(f'CREATE TABLE "{table_name}" ({col_defs})')
        placeholders = ", ".join("?" for _ in cols)
        values = [
            [
                json.dumps(item.get(c)) if isinstance(item.get(c), (dict, list)) else item.get(c)
                for c in cols
            ]
            for item in parsed
            if isinstance(item, dict)
        ]
        self.conn.executemany(f'INSERT INTO "{table_name}" VALUES ({placeholders})', values)
        self.conn.commit()

    def introspect(self) -> list[TableInfo]:
        cur = self.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        table_names = [r[0] for r in cur.fetchall()]
        tables: list[TableInfo] = []
        for tname in table_names:
            pragma = self.conn.execute(f'PRAGMA table_info("{tname}")').fetchall()
            cols = [
                ColumnInfo(
                    name=row[1],
                    data_type=row[2] or "TEXT",
                    nullable=not bool(row[3]),
                    primary_key=bool(row[5]),
                )
                for row in pragma
            ]
            rc = self.conn.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0]
            try:
                sample_cur = self.conn.execute(f'SELECT * FROM "{tname}" LIMIT 12')
                _populate_examples(cols, [d[0] for d in sample_cur.description], [list(r) for r in sample_cur.fetchall()])
            except Exception:
                pass
            tables.append(TableInfo(name=tname, columns=cols, row_count=rc))
        self.tables = sorted(tables, key=lambda x: x.name)
        return self.tables

    def preview_table(self, table: str, limit: int = 10) -> QueryExecutionResult:
        if table not in {t.name for t in self.tables}:
            raise ValueError(f"Unknown table: {table}")
        return self.execute_sql(f'SELECT * FROM "{table}" LIMIT {int(limit)}', limit=limit)

    def execute_sql(self, sql: str, limit: int = 200) -> QueryExecutionResult:
        ok, err = validate_readonly_sql(sql)
        if not ok:
            raise ValueError(err)
        t0 = time.perf_counter()
        cur = self.conn.execute(sql)
        columns = [d[0] for d in cur.description] if cur.description else []
        rows = [list(r) for r in cur.fetchmany(limit)]
        latency = round((time.perf_counter() - t0) * 1000, 1)
        return QueryExecutionResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            latency_ms=latency,
            executed_query=sql,
        )


class ConnectionRegistry:
    def __init__(self) -> None:
        self._connections: dict[str, BaseConnector] = {}
        self._env_initialized = False

    def init_from_env(self) -> None:
        if self._env_initialized:
            return
        self._env_initialized = True

        supa_url = os.getenv("SUPABASE_URL", "").strip()
        supa_key = os.getenv("SUPABASE_ANON_KEY", "").strip() or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        if supa_url and supa_key:
            try:
                self.add_supabase("Supabase (.env)", supa_url, supa_key)
            except Exception:
                pass

        db_url = os.getenv("DATABASE_URL", "").strip()
        if db_url:
            try:
                self.add_sql("Database (.env)", db_url)
            except Exception:
                pass

    def add_supabase(self, name: str, url: str, api_key: str, table_hints: Optional[list[str]] = None) -> BaseConnector:
        conn_id = f"supa_{uuid.uuid4().hex[:8]}"
        conn = SupabaseConnector(conn_id=conn_id, name=name or "Supabase Live", url=url, api_key=api_key, table_hints=table_hints)
        conn.introspect()
        self._connections[conn_id] = conn
        return conn

    def add_sql(self, name: str, connection_url: str) -> BaseConnector:
        conn_id = f"db_{uuid.uuid4().hex[:8]}"
        conn = SQLAlchemyConnector(conn_id=conn_id, name=name or "SQL Database", connection_url=connection_url)
        conn.introspect()
        self._connections[conn_id] = conn
        return conn

    def add_file(self, name: str, filename: str, content: bytes) -> BaseConnector:
        conn_id = f"file_{uuid.uuid4().hex[:8]}"
        conn = FileSQLiteConnector(conn_id=conn_id, name=name or filename, filename=filename, content=content)
        conn.introspect()
        self._connections[conn_id] = conn
        return conn

    def get(self, conn_id: str) -> Optional[BaseConnector]:
        return self._connections.get(conn_id)

    def list_all(self) -> list[BaseConnector]:
        return list(self._connections.values())

    def remove(self, conn_id: str) -> bool:
        return self._connections.pop(conn_id, None) is not None


registry = ConnectionRegistry()
