#!/usr/bin/env bash
# Recon: inspect the HF storage bucket contents + the existing space, print findings.
set -uo pipefail

BASE="https://huggingface.co/buckets/Saksham4540/db-maker-storage/resolve"
DL="$HOME/dl"
mkdir -p "$DL"
redact() { sed -E 's/hf_[A-Za-z0-9]{20,}/hf_[REDACTED]/g'; }

echo "=========== TOKEN CHECK ==========="
curl -s --max-time 20 -H "Authorization: Bearer $HF_TOKEN" https://huggingface.co/api/whoami-v2 \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('user:',d.get('name'));print('type:',d.get('type'));print('auth:',[a.get('role') for a in d.get('auth',{}).get('accessToken',{}).get('fineGrainedScopes',{}).get('global',[])]) if d.get('auth') else print('scopes: (classic token)')" 2>/dev/null || echo "whoami failed"

echo "=========== DISK ==========="
df -h /

echo "=========== job_status.log ==========="
curl -sSL --max-time 60 -H "Authorization: Bearer $HF_TOKEN" "$BASE/job_status.log?download=true" -o "$DL/job_status.log" \
  && cat "$DL/job_status.log" | redact || echo "FAILED to fetch job_status.log"

echo "=========== public access test (no token) ==========="
curl -sI --max-time 30 "$BASE/job_status.log" | head -8 || true

echo "=========== datahere dataset ==========="
curl -s --max-time 30 "https://huggingface.co/api/datasets/Saksham4540/datahere" | head -c 2000; echo
curl -s --max-time 30 "https://huggingface.co/api/datasets/Saksham4540/datahere/tree/main" | head -c 2000; echo

# ---------- helpers ----------
dl() { # $1=path  $2=dest
  echo "--- downloading $1 ---"
  curl -sSL --max-time 1800 --retry 3 -H "Authorization: Bearer $HF_TOKEN" "$BASE/$1?download=true" -o "$2" \
    && ls -l "$2" || { echo "DOWNLOAD FAILED: $1"; return 1; }
}

sqlite_inspect() { # $1=file  $2=label
  local f="$1"
  echo "===== SQLITE INSPECT: $2 ====="
  ls -l "$f"
  head -c 16 "$f" | od -c | head -1
  echo "-- integrity quick check --"
  timeout 60 sqlite3 "$f" "PRAGMA quick_check;" | head -3 || echo "(quick_check timed out)"
  echo "-- tables --"
  timeout 60 sqlite3 "$f" "SELECT type||' '||name FROM sqlite_master WHERE type IN ('table','view') ORDER BY name;" || echo "(schema read failed)"
  echo "-- schema sql (first 12000 chars) --"
  timeout 60 sqlite3 "$f" "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL LIMIT 200;" | head -c 12000 || true
  echo
  echo "-- row counts (20s budget per table) --"
  timeout 60 sqlite3 "$f" "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';" | while read -r t; do
    c=$(timeout 20 sqlite3 "$f" "SELECT count(*) FROM \"$t\";" 2>/dev/null) || c="(timeout)"
    echo "  $t: $c"
  done
}

# ---------- demo.zip (3 MB) ----------
echo "############ demo.zip ############"
if dl "demo.zip" "$DL/demo.zip"; then
  unzip -l "$DL/demo.zip" || echo "(unzip -l failed)"
  mkdir -p "$DL/demo"
  unzip -o -q "$DL/demo.zip" -d "$DL/demo" || true
  find "$DL/demo" -type f -exec ls -l {} \;
  while IFS= read -r f; do
    if head -c 16 "$f" | grep -q "SQLite format 3"; then sqlite_inspect "$f" "demo/$(basename "$f")"; fi
  done < <(find "$DL/demo" -type f)
  rm -rf "$DL/demo" "$DL/demo.zip"
fi
df -h /

# ---------- dat.rar (105 MB) ----------
echo "############ dat.rar ############"
if dl "dat.rar" "$DL/dat.rar"; then
  (unrar l "$DL/dat.rar" 2>/dev/null || 7z l "$DL/dat.rar" 2>/dev/null || bsdtar -tvf "$DL/dat.rar") | head -60 || echo "(listing failed)"
  mkdir -p "$DL/dat"
  (unrar x -o+ "$DL/dat.rar" "$DL/dat/" 2>/dev/null || 7z x -y -o"$DL/dat" "$DL/dat.rar" >/dev/null 2>&1 || bsdtar -xf "$DL/dat.rar" -C "$DL/dat") || echo "(extraction failed)"
  find "$DL/dat" -type f -exec ls -l {} \;
  while IFS= read -r f; do
    if head -c 16 "$f" | grep -q "SQLite format 3"; then sqlite_inspect "$f" "dat/$(basename "$f")"; fi
  done < <(find "$DL/dat" -type f)
  rm -rf "$DL/dat" "$DL/dat.rar"
fi
df -h /

# ---------- D.7z (342 MB; identical hash to da.7z) ----------
echo "############ D.7z ############"
if dl "D.7z" "$DL/D.7z"; then
  7z l "$DL/D.7z" | head -80 || echo "(7z list failed)"
  mkdir -p "$DL/D"
  7z x -y -o"$DL/D" "$DL/D.7z" >/dev/null 2>&1 || echo "(7z extract failed)"
  find "$DL/D" -type f -exec ls -l {} \; | head -100
  while IFS= read -r f; do
    if head -c 16 "$f" | grep -q "SQLite format 3"; then sqlite_inspect "$f" "D/$(basename "$f")"; fi
  done < <(find "$DL/D" -type f)
  rm -rf "$DL/D" "$DL/D.7z"
fi
df -h /

# ---------- whoosh-bike.db (1.47 GB) ----------
echo "############ whoosh-bike.db ############"
if dl "whoosh-bike.db" "$DL/whoosh-bike.db"; then
  sqlite_inspect "$DL/whoosh-bike.db" "whoosh-bike.db"
  rm -f "$DL/whoosh-bike.db"
fi
df -h /

# ---------- old/combined.db (7.76 GB) ----------
echo "############ old/combined.db ############"
if dl "old/combined.db" "$DL/old_combined.db"; then
  sqlite_inspect "$DL/old_combined.db" "old/combined.db"
  rm -f "$DL/old_combined.db"
fi
df -h /

# ---------- space clone ----------
echo "############ SPACE: Saksham4540/db-maker ############"
rm -rf "$DL/space"
if git clone --depth 1 "https://Saksham4540:${HF_TOKEN}@huggingface.co/spaces/Saksham4540/db-maker" "$DL/space" 2>&1 | redact; then
  echo "-- files --"
  (cd "$DL/space" && find . -path ./.git -prune -o -type f -print | head -60)
  for f in README.md requirements.txt app.py api.py main.py Dockerfile index.html package.json Procfile; do
    if [ -f "$DL/space/$f" ]; then
      echo "----- space/$f (first 14000 chars) -----"
      head -c 14000 "$DL/space/$f" | redact
      echo
    fi
  done
  echo "-- any other .py/.html/.js files --"
  (cd "$DL/space" && find . -path ./.git -prune -o \( -name "*.py" -o -name "*.html" -o -name "*.js" \) -type f -print | grep -v -E "app.py|api.py|main.py" | head -20)
  echo "-- LFS files in space --"
  (cd "$DL/space" && git lfs ls-files 2>/dev/null | head -20 || true)
else
  echo "SPACE CLONE FAILED"
fi
rm -rf "$DL/space"

# ---------- huggingface_hub bucket write test ----------
echo "############ bucket write test (huggingface_hub) ############"
pip install -q -U huggingface_hub 2>&1 | tail -1
python3 - <<'EOF' 2>&1 | redact
import traceback
from huggingface_hub import HfApi
import os
api = HfApi(token=os.environ.get("HF_TOKEN"))
for rt in ("bucket", "dataset", None):
    try:
        res = api.upload_file(
            path_or_fileobj=b"arena write test - safe to delete",
            path_in_repo="arena-write-test.txt",
            repo_id="Saksham4540/db-maker-storage",
            repo_type=rt or "dataset",
        )
        print(f"UPLOAD OK with repo_type={rt}: {res}")
        break
    except Exception as e:
        print(f"repo_type={rt} failed: {type(e).__name__}: {str(e)[:300]}")
EOF

echo "=========== FINAL DISK ==========="
df -h /
echo "RECON DONE"

# trigger recon run
