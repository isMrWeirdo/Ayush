#!/usr/bin/env bash
# Local fallback: run the exact same build on your own machine.
#   export HF_TOKEN=hf_xxx   &&  bash scripts/local_build.sh
# Needs: python3, curl, git, git-lfs, 7z (p7zip-full), unzip, unrar  and ~60 GB free disk.
set -euo pipefail
: "${HF_TOKEN:?export HF_TOKEN=hf_... first}"

if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -qq && sudo apt-get install -y -qq sqlite3 p7zip-full p7zip-rar unrar unzip zip git-lfs curl || true
fi
git lfs install || true
pip install -q -U huggingface_hub || true

python3 "$(dirname "$0")/build_db.py" --include-old "${INCLUDE_OLD:-auto}" --publish "${PUBLISH:-true}"
