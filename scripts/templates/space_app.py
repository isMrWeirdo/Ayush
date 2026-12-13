"""db-maker — read-only REST API over the combined SQLite database.

Auto-built by the db-maker pipeline (bucket -> heavy extract -> combined.db).
"""
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

DB_PATH = Path(os.environ.get("DB_PATH", "/app/combined.db"))
DOWNLOAD_URLS = [
    os.environ.get("DB_FALLBACK_URL", ""),
    f"https://huggingface.co/spaces/{os.environ.get('SPACE_ID', 'Saksham4540/db-maker')}/resolve/main/combined.db",
    "https://huggingface.co/buckets/Saksham4540/db-maker-storage/resolve/combined.db",
    "https://huggingface.co/buckets/Saksham4540/db-maker-storage/resolve/old/combined.db",
]
DOWNLOAD_URLS = [u for u in DOWNLOAD_URLS if u]
MAX_ROWS = 1000
QUERY_TIMEOUT_MS = 20000

app = FastAPI(title="db-maker API", description="Read-only REST API over the combined SQLite database", version="2.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

_state = {
    "downloading": False,
    "download_bytes": 0,
    "download_total": 0,
    "download_error": None,
    "row_counts": {},          # table -> rows (cached)
    "counts_done": False,
    "db_size": 0,
}
_counts_lock = threading.Lock()

BLOCKED = re.compile(
    r"\b(attach|detach|insert|update|delete|drop|alter|create|replace|vacuum|reindex|analyze|pragma)\b",
    re.I,
)
BLOCKED_FN = re.compile(r"\b(readfile|writefile|load_extension|fts3_tokenizer)\s*\(", re.I)


def db_ready() -> bool:
    return DB_PATH.exists() and DB_PATH.stat().st_size > 4096


def background_download():
    if db_ready():
        _state["db_size"] = DB_PATH.stat().st_size
        return
    for url in DOWNLOAD_URLS:
        try:
            _state["downloading"] = True
            _state["download_error"] = None
            req = Request(url, headers={"Authorization": "Bearer " + os.environ.get("HF_TOKEN", "")} if os.environ.get("HF_TOKEN") else {})
            with urlopen(req, timeout=60) as resp, open(str(DB_PATH) + ".part", "wb") as f:
                _state["download_total"] = int(resp.headers.get("Content-Length") or 0)
                while True:
                    chunk = resp.read(1 << 22)
                    if not chunk:
                        break
                    f.write(chunk)
                    _state["download_bytes"] += len(chunk)
            shutil.move(str(DB_PATH) + ".part", str(DB_PATH))
            _state["db_size"] = DB_PATH.stat().st_size
            _state["downloading"] = False
            return
        except Exception as e:  # noqa: BLE001
            _state["download_error"] = f"{type(e).__name__}: {e}"[:300]
            _state["downloading"] = False
            Path(str(DB_PATH) + ".part").unlink(missing_ok=True)
    _state["download_error"] = _state["download_error"] or "all fallback urls failed"


@app.on_event("startup")
def startup():
    threading.Thread(target=background_download, daemon=True).start()


def get_conn():
    if not db_ready():
        raise HTTPException(503, "combined.db not ready yet (downloading) — check /health")
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=15)
    con.execute("PRAGMA query_only=1")
    con.execute("PRAGMA mmap_size=1073741824")
    return con


def compute_counts():
    try:
        con = get_conn()
    except HTTPException:
        time.sleep(20)
        try:
            con = get_conn()
        except HTTPException:
            return
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for n in names:
        try:
            c = con.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0]
        except Exception:
            c = -1
        with _counts_lock:
            _state["row_counts"][n] = c
    with _counts_lock:
        _state["counts_done"] = True
    con.close()


@app.on_event("startup")
def start_counts():
    threading.Thread(target=compute_counts, daemon=True).start()


def guard_sql(sql: str, limit: int) -> str:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise HTTPException(400, "empty sql")
    if len(sql) > 20000:
        raise HTTPException(400, "sql too long")
    if BLOCKED.search(sql) or BLOCKED_FN.search(sql):
        raise HTTPException(400, "only read-only SELECT/WITH queries are allowed")
    first = sql.lstrip("(\t\r\n ")[:10].lower()
    if not (first.startswith("select") or first.startswith("with")):
        raise HTTPException(400, "only read-only SELECT/WITH queries are allowed")
    limit = max(1, min(int(limit or 200), MAX_ROWS))
    if first.startswith("with"):
        if not re.search(r"\blimit\s+\d+", sql, re.I):
            sql = sql + f" LIMIT {limit}"
        return sql, limit
    return f"SELECT * FROM ({sql}) LIMIT {limit}", limit


def run_query(sql, limit):
    guarded, limit = guard_sql(sql, limit)
    con = get_conn()
    con.execute(f"PRAGMA mmap_size=1073741824")
    deadline = time.time() + QUERY_TIMEOUT_MS / 1000

    def too_long():
        return time.time() > deadline

    con.set_progress_handler(too_long, 100000)
    try:
        cur = con.execute(guarded)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(limit)
    except sqlite3.Error as e:
        raise HTTPException(400, f"SQL error: {e}")
    finally:
        con.close()
    return cols, rows


def rows_to_csv(cols, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow(["" if v is None else (v if not isinstance(v, bytes) else v.hex()) for v in r])
    return buf.getvalue()


@app.get("/", response_class=HTMLResponse)
def home():
    tables = list_tables_safe()
    n = len(tables) if tables else 0
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>db-maker</title>
<style>body{{font-family:ui-sans-serif,system-ui;margin:2rem auto;max-width:880px;color:#e6e6e6;background:#111;padding:0 1rem}}
h1{{color:#fff}} a{{color:#7db4ff}} input,button{{font-size:1rem;padding:.5rem}} input{{width:70%;background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:6px}}
button{{background:#2f6fde;color:#fff;border:0;border-radius:6px;cursor:pointer}} pre{{background:#1c1c1c;padding:1rem;border-radius:8px;overflow:auto;max-height:420px}}
.card{{background:#1c1c1c;border-radius:10px;padding:1rem 1.25rem;margin:1rem 0}}</style></head><body>
<h1>🗄️ db-maker — combined database API</h1>
<div class="card">One SQLite database merged from every source in <b>db-maker-storage</b>. Read-only SQL API.
<div>Tables: <b>{n}</b> · DB size: <b>{(_state['db_size'] or (DB_PATH.stat().st_size if db_ready() else 0)) / 1e9:.2f} GB</b></div>
<div>Docs: <a href="/docs">/docs</a> · Tables: <a href="/tables">/tables</a> · Health: <a href="/health">/health</a> · Download: <a href="/download">/download</a></div></div>
<div class="card"><b>SQL console</b> (read-only, e.g. <code>SELECT * FROM some_table LIMIT 10</code>)<br><br>
<input id="sql" placeholder="SELECT ..."><button onclick="go()">Run</button><pre id="out">result here</pre></div>
<script>async function go(){{const s=document.getElementById('sql').value;const o=document.getElementById('out');o.textContent='running...';
const r=await fetch('/query?format=json&limit=100&sql='+encodeURIComponent(s));const j=await r.json();o.textContent=JSON.stringify(j,null,1);}}</script>
</body></html>"""


def list_tables_safe():
    try:
        con = get_conn()
        t = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        con.close()
        return t
    except HTTPException:
        return []


@app.get("/health")
def health():
    d = {"status": "ok" if db_ready() else "starting",
         "db_present": db_ready(),
         "db_size_gb": round(_state["db_size"] / 1e9, 3) if _state["db_size"] else round(DB_PATH.stat().st_size / 1e9, 3) if db_ready() else 0,
         "downloading": _state["downloading"],
         "download_progress_mb": round(_state["download_bytes"] / 1e6),
         "download_total_mb": round(_state["download_total"] / 1e6),
         "download_error": _state["download_error"],
         "counts_done": _state["counts_done"],
         "tables_known": len(_state["row_counts"])}
    return d


@app.get("/tables")
def tables():
    names = list_tables_safe()
    out = []
    for n in names:
        with _counts_lock:
            c = _state["row_counts"].get(n)
        out.append({"name": n, "rows": c})
    return {"count": len(out), "tables": out}


@app.get("/schema/{table}")
def schema(table: str):
    con = get_conn()
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if not row:
        con.close()
        raise HTTPException(404, f"table {table!r} not found")
    cols = [{"name": r[1], "type": r[2]} for r in con.execute(f'PRAGMA table_info("{table}")')]
    try:
        sample = cur_sample(con, table)
    except Exception:
        sample = []
    con.close()
    return {"table": table, "sql": row[0], "columns": cols, "sample_rows": sample}


def cur_sample(con, table):
    cur = con.execute(f'SELECT * FROM "{table}" LIMIT 5')
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


@app.get("/table/{table}")
def table_rows(table: str, limit: int = 50, offset: int = 0, q: str = "", format: str = "json"):
    limit = max(1, min(limit, MAX_ROWS))
    offset = max(0, offset)
    con = get_conn()
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        con.close()
        raise HTTPException(404, f"table {table!r} not found")
    where = ""
    args: list = []
    if q:
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
        if cols:
            where = " WHERE " + " OR ".join(f'"{c}" LIKE ?' for c in cols)
            args = [f"%{q}%"] * len(cols)
    cur = con.execute(f'SELECT * FROM "{table}"{where} LIMIT ? OFFSET ?', args + [limit, offset])
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    con.close()
    if format.lower() == "csv":
        return StreamingResponse(iter([rows_to_csv(cols, rows)]), media_type="text/csv")
    return {"table": table, "count": len(rows), "offset": offset, "columns": cols,
            "rows": [dict(zip(cols, r)) for r in rows]}


@app.get("/query")
def query(sql: str, limit: int = 200, format: str = "json"):
    cols, rows = run_query(sql, limit)
    if format.lower() == "csv":
        return StreamingResponse(iter([rows_to_csv(cols, rows)]), media_type="text/csv")
    return {"columns": cols, "count": len(rows), "rows": [dict(zip(cols, r)) for r in rows]}


@app.get("/stats")
def stats():
    con = get_conn()
    manifest = []
    try:
        cur = con.execute("SELECT source_label, source_path, source_table, dest_table, rows FROM _arena_manifest")
        manifest = [dict(zip(["source_label", "source_path", "source_table", "dest_table", "rows"], r)) for r in cur.fetchall()]
    except Exception:
        pass
    ntab = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    con.close()
    return {"db_size_gb": round(DB_PATH.stat().st_size / 1e9, 3), "tables": ntab,
            "manifest_entries": len(manifest), "manifest": manifest[:500]}


@app.get("/download")
def download():
    if not db_ready():
        raise HTTPException(503, "db not ready")
    return RedirectResponse(f"https://huggingface.co/spaces/{os.environ.get('SPACE_ID', 'Saksham4540/db-maker')}/resolve/main/combined.db")
