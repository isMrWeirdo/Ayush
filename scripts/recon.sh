#!/usr/bin/env bash
# Quick recon of the HF storage bucket + space. Token optional (public parts work without).
set -uo pipefail

BASE="https://huggingface.co/buckets/Saksham4540/db-maker-storage/resolve"
DL="$HOME/dl"
mkdir -p "$DL"
redact() { sed -E 's/hf_[A-Za-z0-9]{20,}/hf_[REDACTED]/g'; }

echo "=========== TOKEN ==========="
if [ -n "${HF_TOKEN:-}" ]; then
  curl -s --max-time 20 -H "Authorization: Bearer $HF_TOKEN" https://huggingface.co/api/whoami-v2 \
    | python3 -c "import sys,json;d=json.load(sys.stdin);print('user:',d.get('name'))" || echo "whoami failed"
else
  echo "(no token supplied — public access only)"
fi

echo "=========== DISK ==========="
df -h /

dl() { curl -sSL --max-time 1800 --retry 3 ${HF_TOKEN:+-H "Authorization: Bearer $HF_TOKEN"} "$BASE/$1?download=true" -o "$2" && ls -l "$2"; }

sqlite_inspect() {
  echo "===== SQLITE: $1 ====="
  timeout 60 sqlite3 "$2" "SELECT type||' '||name FROM sqlite_master WHERE type IN ('table','view') ORDER BY name;" || echo "(schema read failed)"
  echo "-- row counts (15s budget/table) --"
  timeout 60 sqlite3 "$2" "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';" | while read -r t; do
    c=$(timeout 15 sqlite3 "$2" "SELECT count(*) FROM \"$t\";" 2>/dev/null) || c="(timeout)"
    echo "  $t: $c"
  done
}

echo "############ demo.zip ############"
if dl "demo.zip" "$DL/demo.zip"; then
  unzip -l "$DL/demo.zip" | head -40
  unzip -o -q "$DL/demo.zip" -d "$DL/demo" || true
  find "$DL/demo" -type f -exec sh -c 'head -c 16 "$1" | grep -q "SQLite format 3" && sqlite_inspect "$1" || ls -l "$1"' _ {} \;
  rm -rf "$DL/demo" "$DL/demo.zip"
fi

echo "############ dat.rar ############"
if dl "dat.rar" "$DL/dat.rar"; then
  (7z l "$DL/dat.rar" 2>/dev/null || unrar l "$DL/dat.rar" 2>/dev/null || bsdtar -tvf "$DL/dat.rar") | head -50
  mkdir -p "$DL/dat"; 7z x -y -o"$DL/dat" "$DL/dat.rar" >/dev/null 2>&1 || unrar x -o+ "$DL/dat.rar" "$DL/dat/" >/dev/null 2>&1 || bsdtar -xf "$DL/dat.rar" -C "$DL/dat" || true
  find "$DL/dat" -type f -exec sh -c 'head -c 16 "$1" | grep -q "SQLite format 3" && sqlite_inspect "$1" || ls -l "$1"' _ {} \;
  rm -rf "$DL/dat" "$DL/dat.rar"
fi

echo "############ D.7z (identical to da.7z) ############"
if dl "D.7z" "$DL/D.7z"; then
  7z l "$DL/D.7z" | head -60
  mkdir -p "$DL/D"; 7z x -y -o"$DL/D" "$DL/D.7z" >/dev/null 2>&1 || true
  find "$DL/D" -type f -exec sh -c 'head -c 16 "$1" | grep -q "SQLite format 3" && sqlite_inspect "$1" || ls -l "$1"' _ {} \; | head -120
  rm -rf "$DL/D" "$DL/D.7z"
fi

echo "############ whoosh-bike.db ############"
if dl "whoosh-bike.db" "$DL/whoosh-bike.db"; then sqlite_inspect "whoosh-bike.db" "$DL/whoosh-bike.db"; rm -f "$DL/whoosh-bike.db"; fi

echo "############ old/combined.db ############"
if dl "old/combined.db" "$DL/old_combined.db"; then sqlite_inspect "old/combined.db" "$DL/old_combined.db"; rm -f "$DL/old_combined.db"; fi

echo "############ SPACE: Saksham4540/db-maker ############"
rm -rf "$DL/space"
AUTH=""; [ -n "${HF_TOKEN:-}" ] && AUTH="Saksham4540:${HF_TOKEN}@"
if git clone --depth 1 "https://${AUTH}huggingface.co/spaces/Saksham4540/db-maker" "$DL/space" 2>&1 | redact; then
  (cd "$DL/space" && find . -path ./.git -prune -o -type f -print | head -40)
  for f in README.md app.py api.py main.py requirements.txt Dockerfile; do
    [ -f "$DL/space/$f" ] && { echo "----- space/$f (first 10000 chars) -----"; head -c 10000 "$DL/space/$f" | redact; echo; }
  done
else
  echo "SPACE CLONE FAILED (private space without token?)"
fi
rm -rf "$DL/space"

echo "=========== FINAL DISK ==========="
df -h /
echo "RECON DONE"
