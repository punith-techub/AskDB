from dataclasses import asdict
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent import TranslatorResponse, audit_database, translate_and_verify
from db_connectors import BaseConnector, registry

ENV_PATH = Path(__file__).parent / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=True)

app = FastAPI(title="AI Live Data & Engineering Agent", version="2.0.0")

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _serialize_connector(conn: BaseConnector) -> dict:
    return {
        "conn_id": conn.conn_id,
        "name": conn.name,
        "kind": conn.kind,
        "dialect": conn.dialect,
        "tables": [
            {
                "name": t.name,
                "row_count": t.row_count,
                "columns": [asdict(c) for c in t.columns],
            }
            for t in conn.tables
        ],
    }


class SupabaseConnectRequest(BaseModel):
    url: str = Field(..., min_length=4)
    api_key: str = Field(..., min_length=10)
    name: str = Field(default="Supabase Live")
    tables: Optional[str] = Field(default=None, description="Optional comma-separated table names")


class SQLConnectRequest(BaseModel):
    connection_url: str = Field(..., min_length=6)
    name: str = Field(default="External Database")


class HistoryTurn(BaseModel):
    query: str
    code: str


class TranslateRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=3000)
    mode: str = Field(default="auto", pattern="^(auto|sql|regex|cron)$")
    connection_id: Optional[str] = None
    history: list[HistoryTurn] = Field(default_factory=list)


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/connections")
def list_connections():
    registry.init_from_env()
    return {"connections": [_serialize_connector(c) for c in registry.list_all()]}


@app.post("/api/connections/supabase")
def connect_supabase(req: SupabaseConnectRequest):
    try:
        hints = [t.strip() for t in (req.tables or "").split(",") if t.strip()]
        conn = registry.add_supabase(
            name=req.name.strip(),
            url=req.url.strip(),
            api_key=req.api_key.strip(),
            table_hints=hints,
        )
        return {"connection": _serialize_connector(conn)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/connections/sql")
def connect_sql(req: SQLConnectRequest):
    try:
        conn = registry.add_sql(name=req.name.strip(), connection_url=req.connection_url.strip())
        return {"connection": _serialize_connector(conn)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Database connection failed: {exc}")


@app.post("/api/connections/upload")
async def upload_dataset(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename.")
    content = await file.read()
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File exceeds 25 MB limit.")
    try:
        conn = registry.add_file(name=file.filename, filename=file.filename, content=content)
        return {"connection": _serialize_connector(conn)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to load file: {exc}")


@app.post("/api/connections/{conn_id}/refresh")
def refresh_connection(conn_id: str):
    conn = registry.get(conn_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found.")
    try:
        conn.introspect()
        return {"connection": _serialize_connector(conn)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/connections/{conn_id}/preview/{table}")
def preview_table(conn_id: str, table: str, limit: int = 20):
    conn = registry.get(conn_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found.")
    try:
        res = conn.preview_table(table=table, limit=min(max(limit, 1), 100))
        return {
            "table": table,
            "columns": res.columns,
            "rows": res.rows,
            "row_count": res.row_count,
            "total_count": res.total_count,
            "latency_ms": res.latency_ms,
            "source_note": res.source_note,
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/connections/{conn_id}")
def delete_connection(conn_id: str):
    if not registry.remove(conn_id):
        raise HTTPException(status_code=404, detail="Connection not found.")
    return {"deleted": conn_id}


@app.post("/api/connections/{conn_id}/audit", response_model=TranslatorResponse)
def audit_conn(conn_id: str):
    conn = registry.get(conn_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found.")
    try:
        return audit_database(conn)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Database scan failed: {exc}")


@app.post("/api/translate", response_model=TranslatorResponse)
def translate(req: TranslateRequest):
    connector = None
    if req.connection_id:
        connector = registry.get(req.connection_id)
        if not connector:
            raise HTTPException(status_code=404, detail="Selected database connection no longer exists. Please reconnect.")
    try:
        return translate_and_verify(
            query=req.query.strip(),
            mode_hint=req.mode,
            connector=connector,
            history=[h.model_dump() for h in req.history],
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Agent execution failed: {exc}")
