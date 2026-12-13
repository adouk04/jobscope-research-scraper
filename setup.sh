#!/usr/bin/env bash
# One-time setup on a new Mac or Linux machine: ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"

PY=""
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)' 2>/dev/null; then
    PY="$candidate"
    break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.11, 3.12 or 3.13 is required (Mac: brew install python@3.12)." >&2
  exit 1
fi

if [ ! -x venv/bin/python ]; then
  echo "Creating virtual environment with $PY..."
  "$PY" -m venv venv
fi

echo "Installing Python packages..."
venv/bin/python -m pip install --upgrade pip >/dev/null
venv/bin/python -m pip install -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  echo
  echo "Created .env from .env.example. Put your DATABASE_URL in it, then run:"
  echo "  venv/bin/python scripts/check_setup.py --browser"
  exit 0
fi

echo
venv/bin/python scripts/check_setup.py --browser || true
echo
echo "To scrape later, run: venv/bin/python -m scraper.orchestrator"
