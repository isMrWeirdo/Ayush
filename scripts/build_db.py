#!/usr/bin/env python3
"""
db-maker pipeline worker (runs on GitHub Actions or locally):
  1. Download every database/archive in HF bucket Saksham4540/db-maker-storage
  2. Heavy-extract (recursive, multi-part, nested archives)
  3. Combine every SQLite DB (+ CSVs) into ONE combined.db
  4. Publish combined.db + a REST API to the HF Space Saksham4540/db-maker
"""
import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

BUCKET = "Saksham4540/db-maker-storage"
SPACE = "Saksham4540/db-maker"
BASE = f"https://huggingface.co/buckets/{BUCKET}/resolve"
TOKEN = os.environ.get("HF_TOKEN", "").strip()
WORK = Path(os.environ.get("WORK_DIR", str(Path.home() / "dbwork")))
DL = WORK / "dl"
EX = WORK / "extracted"
OUT = WORK / "combined.db"
IN_SPACE_MAX_BYTES = 15 * 1024**3  # commit db into the space repo if <= 15 GB
TEMPLATES = Path(__file__).parent / "templates"

RTO_PARTS = [f"RTO MalDev.zip.{i:03d}" for i in range(1, 5)]
DOWNLOADS = [
    {"path": "demo.zip", "label": "demo_zip"},
    {"path": "dat.rar", "label": "dat_rar"},
    {"path": "D.7z", "label": "d_7z"},
    {"path": "whoosh-bike.db", "label": "whoosh_bike"},
    {"path": "old/combined.db", "label": "old_combined", "old": True},
]
SKIP_FILES = {"da.7z": "identical xet hash to D.7z (duplicate)"}
SESSION_FILES = ["session/telegram_session.session", "session/telegram_session_2.session"]

ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".tar", ".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz"}
SQLITE_MAGIC = b"SQLite format 3\x00"

T0 = time.time()
MANIFEST = []  # (source_label, source_table, dest_table, rows)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def redact(s):
    return re.sub(r"hf_[A-Za-z0-9]{20,}", "hf_[REDACTED]", str(s))


def auth_header():
    return {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}


def url_for(path):
    return f"{BASE}/{quote(path)}?download=true"


def dl_file(path, dest, expected_min=1024):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    url = url_for(path)
    for attempt in range(1, 6):
        cmd = ["curl", "-sSL", "--fail", "-C", "-", "--retry", "3", "--retry-delay", "5",
               "--connect-timeout", "30", "--max-time", "3600",
               "-H", f"Authorization: Bearer {TOKEN}" if TOKEN else "X-No-Auth: 1",
               url, "-o", str(dest)]
        cmd = [c for c in cmd if c != "X-No-Auth: 1"] if not TOKEN else cmd
        rc = subprocess.run(cmd).returncode
        if rc == 0 and dest.exists() and dest.stat().st_size >= expected_min:
            log(f"downloaded {path} -> {dest} ({dest.stat().st_size / 1e9:.2f} GB)")
            return dest
        log(f"download attempt {attempt} for {path} failed rc={rc}, retrying...")
        time.sleep(5)
    raise RuntimeError(f"could not download {path}")


def free_gb():
    return shutil.disk_usage(WORK).free / 1e9


def qi(name):
    return '"' + str(name).replace('"', '""') + '"'


def sanitize(name):
    return re.sub(r"[^0-9A-Za-z_]+", "_", str(name)).strip("_") or "t"


def run(cmd, **kw):
    log("$ " + " ".join(str(c) for c in cmd)[:200])
    return subprocess.run(cmd, **kw)


# ---------------------------------------------------------------- downloads
def download_all():
    DL.mkdir(parents=True, exist_ok=True)
    items = []
    for spec in DOWNLOADS:
        p = dl_file(spec["path"], DL / Path(spec["path"]).name.replace("/", "_"))
        items.append({"label": spec["label"], "path": p, "old": spec.get("old", False)})
    # RTO multi-part zip: download all parts, extract from .001, delete parts after
    parts = [dl_file(p, DL / p.replace(" ", "_")) for p in RTO_PARTS]
    items.append({"label": "rto_maldev", "path": parts[0], "parts": parts, "kind": "multipart_zip"})
    for skipped, why in SKIP_FILES.items():
        log(f"skipping {skipped}: {why}")
    for s in SESSION_FILES:
        log(f"ignoring {s}: not a database (telegram session file, excluded on purpose)")
    return items


# ---------------------------------------------------------------- extraction
def extract_archive(arc: Path, outdir: Path) -> bool:
    outdir.mkdir(parents=True, exist_ok=True)
    before = sum(1 for _ in outdir.rglob("*"))
    name = arc.name.lower()
    cmds = []
    if name.endswith(".zip"):
        cmds = [
            ["7z", "x", "-y", "-o" + str(outdir), str(arc)],
            ["unzip", "-o", "-q", str(arc), "-d", str(outdir)],
        ]
    elif name.endswith(".7z"):
        cmds = [["7z", "x", "-y", "-o" + str(outdir), str(arc)]]
    elif name.endswith(".rar"):
        cmds = [
            ["unrar", "x", "-o+", str(arc), str(outdir) + "/"],
            ["7z", "x", "-y", "-o" + str(outdir), str(arc)],
            ["bsdtar", "-xf", str(arc), "-C", str(outdir)],
        ]
    elif name.endswith((".tar", ".tgz", ".tbz2", ".txz")):
        cmds = [["tar", "-xf", str(arc), "-C", str(outdir)]]
    elif name.endswith((".gz", ".bz2", ".xz")):
        # single-file decompression
        stem = arc.name[: arc.name.rfind(".")]
        target = outdir / stem
        dec = {"gz": "gzip", "bz2": "bzip2", "xz": "xz"}[arc.suffix[1:]]
        cmds = [["bash", "-c", f"{dec} -dc < {quote(str(arc))} > {quote(str(target))}"]]
    ok = False
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
            if r.returncode == 0:
                ok = True
                break
            log(f"extractor failed ({cmd[0]}): {redact((r.stderr or r.stdout)[-300:])}")
        except Exception as e:
            log(f"extractor error ({cmd[0]}): {e}")
    after = sum(1 for _ in outdir.rglob("*"))
    if ok and after > before:
        log(f"extracted {arc.name} -> {outdir} (+{after - before} entries)")
        return True
    return False


def heavy_extract():
    """recursively extract any archives found in the workspace, depth-capped"""
    depth = 0
    while depth < 6:
        arcs = [p for p in EX.rglob("*") if p.is_file() and p.suffix.lower() in ARCHIVE_EXTS]
        arcs += [p for p in DL.rglob("*") if p.is_file() and p.suffix.lower() in ARCHIVE_EXTS]
        if not arcs:
            break
        log(f"heavy extract pass {depth + 1}: {len(arcs)} archive(s) found")
        for arc in arcs:
            size = arc.stat().st_size
            if size < 100:
                continue
            outdir = arc.parent / (arc.name + "__x")
            if outdir.exists() and any(outdir.iterdir()):
                log(f"already extracted: {arc.name}")
                arc.unlink(missing_ok=True)
                continue
            log(f"extracting {arc.name} ({size / 1e9:.2f} GB), free={free_gb():.1f} GB")
            if extract_archive(arc, outdir):
                arc.unlink(missing_ok=True)  # free disk
            else:
                log(f"WARNING: could not extract {arc}; leaving in place")
        depth += 1
    log(f"heavy extract done in {depth} passes")


def extract_items(items):
    EX.mkdir(parents=True, exist_ok=True)
    for it in items:
        label, path = it["label"], Path(it["path"])
        if path.suffix.lower() == ".db" or path.name.endswith(".db"):
            continue  # raw db sources, no extraction
        if it.get("kind") == "multipart_zip":
            ok = extract_archive(path, EX / label)
            if not ok:
                log("multipart zip via 7z failed; trying cat+unzip fallback")
                merged = DL / "RTO_merged.zip"
                with open(merged, "wb") as w:
                    for part in it["parts"]:
                        with open(part, "rb") as r:
                            shutil.copyfileobj(r, w)
                ok = extract_archive(merged, EX / label)
            if ok:
                for part in it["parts"]:
                    part.unlink(missing_ok=True)
                merged.unlink(missing_ok=True)
            else:
                log("ERROR: could not extract RTO MalDev parts")
            continue
        if extract_archive(path, EX / label):
            path.unlink(missing_ok=True)
        else:
            log(f"ERROR: could not extract {path.name}")
        if free_gb() < 3:
            log(f"LOW DISK after {label}: {free_gb():.1f} GB free")
    heavy_extract()


# ---------------------------------------------------------------- source discovery
def is_sqlite(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except Exception:
        return False


def fingerprint(p: Path):
    h = hashlib.sha256()
    size = p.stat().st_size
    if size < 3 * 1024**3:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 22), b""):
                h.update(chunk)
        return ("full", h.hexdigest())
    h.update(open(p, "rb").read(1 << 20))
    with open(p, "rb") as f:
        f.seek(max(0, size - (1 << 20)))
        h.update(f.read(1 << 20))
    return ("partial", f"{size}:{h.hexdigest()}")


def collect_sources():
    found = []
    for root in (EX, DL):
        for p in Path(root).rglob("*"):
            if not p.is_file() or p.resolve() == OUT.resolve():
                continue
            found.append(p)
    seen, sources, dups = set(), [], 0
    for p in sorted(found, key=lambda x: -x.stat().st_size):
        if is_sqlite(p):
            fp = fingerprint(p)
            if fp in seen:
                dups += 1
                log(f"duplicate db skipped: {p} ({fp[1][:16]})")
                p.unlink()
                continue
            seen.add(fp)
            sources.append(p)
    log(f"collected {len(sources)} unique sqlite dbs ({dups} duplicates skipped)")
    for s in sources[:200]:
        log(f"  source: {s.relative_to(WORK)} ({s.stat().st_size / 1e6:.1f} MB)")
    return sources


def collect_csvs():
    csvs = []
    for p in Path(EX).rglob("*"):
        if p.is_file() and p.suffix.lower() == ".csv" and p.stat().st_size > 512:
            csvs.append(p)
    log(f"collected {len(csvs)} csv files to import")
    return csvs[:500]


# ---------------------------------------------------------------- combining
def table_rows_of(con, schema, table):
    try:
        return con.execute(f"SELECT count(*) FROM {schema}.{qi(table)}").fetchone()[0]
    except Exception:
        return -1


def combine(sources, csvs, include_old="auto"):
    # decide whether old/combined.db (a previous build) should be merged
    old_items = [s for s in sources if "old_combined" in str(s)]
    if include_old in ("false", "0", "no"):
        sources = [s for s in sources if s not in old_items]
        log("old/combined.db excluded by flag")
    elif include_old == "auto" and old_items:
        old_tbls = set()
        con = sqlite3.connect(f"file:{old_items[0]}?mode=ro", uri=True)
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            old_tbls.add(sanitize(t).lower().split("__")[-1])
        con.close()
        other_tbls = set()
        for s in sources:
            if s in old_items:
                continue
            try:
                c2 = sqlite3.connect(f"file:{s}?mode=ro", uri=True)
                for (t,) in c2.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                    other_tbls.add(sanitize(t).lower())
                c2.close()
            except Exception:
                pass
        ov = len(old_tbls & other_tbls) / max(1, len(old_tbls))
        if ov > 0.4:
            sources = [s for s in sources if s not in old_items]
            log(f"old/combined.db looks like a previous build of these sources ({ov:.0%} table overlap) -> excluded (use --include-old true to force)")
        else:
            log(f"old/combined.db kept ({ov:.0%} table overlap)")

    # biggest first so disk can be freed earliest
    sources = sorted(sources, key=lambda p: -p.stat().st_size)
    if OUT.exists():
        OUT.unlink()
    con = sqlite3.connect(str(OUT))
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("PRAGMA cache_size=-500000000")
    con.execute("PRAGMA temp_store=1")

    for src in sources:
        label = sanitize(Path(src).stem)[:40] or "src"
        size_gb = src.stat().st_size / 1e9
        log(f"== combining {label} ({size_gb:.2f} GB), free={free_gb():.1f} GB, elapsed={time.time()-T0:.0f}s")
        try:
            con.execute("ATTACH DATABASE ? AS src", (str(src),))
        except Exception as e:
            log(f"attach failed for {src}: {e}")
            continue
        tables = [r[0] for r in con.execute(
            "SELECT name FROM src.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        virtual = {r[0] for r in con.execute(
            "SELECT name FROM src.sqlite_master WHERE type='table' AND lower(sql) LIKE '%virtual table%'")}
        shadows = {v + suf for v in virtual for suf in
                   ("_data", "_idx", "_content", "_docsize", "_config", "_segments", "_segdir", "_stat")}
        n_done = 0
        for t in tables:
            if t in shadows:
                continue
            base = f"{label}__{sanitize(t)}"[:58]
            dest = base
            i = 2
            while con.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?",
                              (dest,)).fetchone():
                dest = f"{base}_{i}"
                i += 1
            try:
                con.execute(f"CREATE TABLE main.{qi(dest)} AS SELECT * FROM src.{qi(t)}")
                rows = con.execute("SELECT changes()").fetchone()[0]
                MANIFEST.append((label, str(src.relative_to(WORK)), t, dest, rows))
                n_done += 1
                if rows > 1_000_000 or n_done % 25 == 0:
                    log(f"   {dest}: {rows} rows (table {n_done}/{len(tables)})")
            except Exception as e:
                log(f"   FAILED {label}.{t}: {redact(e)[:200]}")
        con.execute("DETACH DATABASE src")
        try:
            src.unlink()
        except Exception:
            pass

    # csv import
    for cpath in csvs:
        if cpath.stat().st_size > 5 * 1024**3:
            log(f"csv too big, skipped: {cpath}")
            continue
        label = sanitize(cpath.stem)[:40] or "csv"
        dest = f"{label}__csv"
        i = 2
        while con.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (dest,)).fetchone():
            dest = f"{label}__csv_{i}"
            i += 1
        log(f"importing csv {cpath.name} ({cpath.stat().st_size / 1e6:.1f} MB) -> {dest}")
        try:
            raw = cpath.read_bytes()[:65536].decode("utf-8", "replace")
            dialect = csv.Sniffer().sniff(raw) if raw.count(",") > raw.count(";") else csv.excel
            with open(cpath, newline="", encoding="utf-8", errors="replace") as f:
                rd = csv.reader(f, dialect)
                header = next(rd)
                cols = [sanitize(h) or f"c{i}" for i, h in enumerate(header)]
            con.execute("CREATE TABLE main.%s (%s)" % (qi(dest), ", ".join(qi(c) + " TEXT" for c in cols)))
            batch, total = [], 0
            with open(cpath, newline="", encoding="utf-8", errors="replace") as f:
                rd = csv.reader(f, dialect)
                next(rd)
                for row in rd:
                    row = (row + [""] * len(cols))[:len(cols)]
                    batch.append(row)
                    if len(batch) >= 20000:
                        con.executemany(f"INSERT INTO main.{qi(dest)} VALUES ({','.join('?' * len(cols))})", batch)
                        total += len(batch)
                        batch = []
                if batch:
                    con.executemany(f"INSERT INTO main.{qi(dest)} VALUES ({','.join('?' * len(cols))})", batch)
                    total += len(batch)
            MANIFEST.append(("csv", str(cpath.relative_to(WORK)), cpath.name, dest, total))
            cpath.unlink(missing_ok=True)
        except Exception as e:
            log(f"csv import failed {cpath.name}: {redact(e)[:200]}")

    con.execute("CREATE TABLE IF NOT EXISTS main._arena_manifest (source_label TEXT, source_path TEXT, source_table TEXT, dest_table TEXT, rows INTEGER)")
    con.executemany("INSERT INTO main._arena_manifest VALUES (?,?,?,?,?)", MANIFEST)
    con.commit()
    size = OUT.stat().st_size
    ntab = con.execute("SELECT count(*) FROM main.sqlite_master WHERE type='table'").fetchone()[0]
    con.close()
    log(f"COMBINED: {OUT} = {size / 1e9:.2f} GB, {ntab} tables, {len(MANIFEST)} source tables, elapsed={time.time() - T0:.0f}s")
    return size


# ---------------------------------------------------------------- publish
def whoami():
    try:
        import urllib.request
        req = Request("https://huggingface.co/api/whoami-v2", headers=auth_header())
        d = json.loads(urlopen(req, timeout=30).read())
        log(f"HF token OK, user={d.get('name')}")
        return d.get("name")
    except Exception as e:
        log(f"HF token check failed: {redact(e)}")
        return None


def snapshot_space(space_dir: Path):
    keep = {}
    for name in os.listdir(space_dir):
        if name == ".git":
            continue
        p = space_dir / name
        if p.is_file() and p.stat().st_size < 2 * 1024**2:
            keep[name] = p.read_text(errors="replace")
    return keep


def space_readme(old_readme: str, title=None, emoji=None) -> str:
    m = re.search(r"title:\s*(.+)", old_readme or "")
    title = (title or (m.group(1).strip() if m else "DB Maker"))[:60]
    m = re.search(r"emoji:\s*(\S+)", old_readme or "")
    emoji = emoji or (m.group(1).strip() if m else "🗄️")
    return (f"---\ntitle: {title}\nemoji: {emoji}\ncolorFrom: gray\ncolorTo: gray\n"
            "sdk: docker\napp_port: 7860\npinned: false\n---\n\n"
            "# db-maker — single combined SQLite database + REST API\n\n"
            f"Sources: every database/archive in the [`{BUCKET}`](https://huggingface.co/buckets/{BUCKET}) bucket, "
            "extracted and merged into one `combined.db`, served by a read-only SQL REST API.\n\n"
            "## Endpoints\n"
            "- `GET /` — HTML query console\n"
            "- `GET /health` — status + stats\n"
            "- `GET /tables` — table list with row counts\n"
            "- `GET /schema/{table}` — columns + sample rows\n"
            "- `GET /table/{table}?limit=50&offset=0&q=text` — paged rows (json/csv)\n"
            "- `GET /query?sql=SELECT...&limit=100&format=json|csv` — read-only SQL\n"
            "- `GET /stats` — build manifest (which sources were merged)\n"
            "- `GET /download` — download combined.db\n")


def publish(db_size):
    space_dir = WORK / "space"
    if space_dir.exists():
        shutil.rmtree(space_dir)
    auth = f"Saksham4540:{TOKEN}@" if TOKEN else ""
    r = run(["git", "clone", "--depth", "1", f"https://{auth}huggingface.co/spaces/{SPACE}", str(space_dir)])
    if r.returncode != 0:
        log("SPACE CLONE FAILED (check token/space); publishing aborted but combined.db is ready at " + str(OUT))
        return False
    orig = snapshot_space(space_dir)
    log("existing space files: " + ", ".join(f"{k}({len(v)}b)" for k, v in orig.items()))
    for name in ("app.py", "main.py", "api.py"):
        if name in orig:
            log(f"----- ORIGINAL {name} (first 6000 chars, redacted) -----")
            print(redact(orig[name][:6000]), flush=True)

    old_readme = orig.get("README.md", "")
    (space_dir / "README.md").write_text(space_readme(old_readme))
    (space_dir / "requirements.txt").write_text(
        (TEMPLATES / "space_requirements.txt").read_text())
    (space_dir / "Dockerfile").write_text((TEMPLATES / "space_Dockerfile").read_text())
    (space_dir / ".dockerignore").write_text(".git\n.gitattributes\n")
    (space_dir / "app.py").write_text((TEMPLATES / "space_app.py").read_text())

    mode = "in-space"
    if db_size <= IN_SPACE_MAX_BYTES:
        log(f"committing combined.db ({db_size / 1e9:.2f} GB) into the space repo")
        shutil.copy2(OUT, space_dir / "combined.db")
        ga = space_dir / ".gitattributes"
        lines = ga.read_text() if ga.exists() else ""
        if "*.db filter=lfs" not in lines:
            ga.write_text((lines + "\n*.db filter=lfs diff=lfs merge=lfs -text\n").lstrip())
    else:
        mode = "bucket"
        log(f"combined.db is {db_size / 1e9:.2f} GB (> 15 GB) -> uploading to bucket, space downloads at runtime")
        ok = False
        try:
            from huggingface_hub import HfApi
            api = HfApi(token=TOKEN)
            for rt in ("bucket", "dataset"):
                try:
                    api.upload_file(path_or_fileobj=str(OUT), path_in_repo="combined.db",
                                    repo_id=f"{BUCKET}" if rt == "bucket" else "Saksham4540/datahere",
                                    repo_type=rt)
                    ok = True
                    break
                except Exception as e:
                    log(f"upload repo_type={rt} failed: {redact(e)[:200]}")
        except Exception as e:
            log(f"huggingface_hub upload failed: {redact(e)[:200]}")
        if not ok:
            log("could not upload db anywhere; space will fall back to old/combined.db URL")

    run(["git", "-C", str(space_dir), "config", "user.name", "arena-agent"])
    run(["git", "-C", str(space_dir), "config", "user.email", "arena-agent@users.noreply.github.com"])
    r = run(["git", "-C", str(space_dir), "add", "-A"])
    r = run(["git", "-C", str(space_dir), "commit", "-m",
             f"Rebuild combined.db from {BUCKET} (heavy extract + merge) + REST API [arena]"], check=False)
    r = run(["git", "-C", str(space_dir), "push", "origin", "main"], check=False)
    if r.returncode != 0:
        log("PUSH TO SPACE FAILED — see log above")
        return False
    log(f"SPACE UPDATED (mode={mode}): https://huggingface.co/spaces/{SPACE}")
    return True


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--include-old", default="auto", choices=["auto", "true", "false"])
    ap.add_argument("--publish", default="true", choices=["true", "false"])
    ap.add_argument("--skip-download", action="store_true")
    ap.add_argument("--skip-combine", action="store_true")
    args = ap.parse_args()

    WORK.mkdir(parents=True, exist_ok=True)
    log(f"work dir: {WORK}, free disk: {free_gb():.1f} GB")
    whoami()

    if not args.skip_download:
        items = download_all()
        extract_items(items)
        log(f"extraction done, free={free_gb():.1f} GB, elapsed={time.time() - T0:.0f}s")

    sources = collect_sources()
    csvs = collect_csvs()
    if not sources:
        log("FATAL: no sqlite sources found")
        sys.exit(1)
    db_size = combine(sources, csvs, include_old=args.include_old)

    # summary
    summary = f"## db-maker build\n\n- combined.db: **{db_size / 1e9:.2f} GB**, {len(MANIFEST)} tables merged\n"
    summary += f"- elapsed: {int((time.time() - T0) / 60)} min\n\n<details><summary>manifest</summary>\n\n"
    summary += "\n".join(f"- `{m[3]}` ← {m[1]}::{m[2]} ({m[4]} rows)" for m in MANIFEST[:400]) + "\n</details>\n"
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(summary)
    log("SUMMARY:\n" + summary)

    if args.publish == "true":
        if not TOKEN:
            log("no HF token -> cannot publish")
            sys.exit(2)
        publish(db_size)
    log("ALL DONE")


if __name__ == "__main__":
    main()
