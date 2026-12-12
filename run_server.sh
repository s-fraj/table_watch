#!/usr/bin/env bash
# Start the TableWatch server (API + web app) on port 8000.
cd "$(dirname "$0")"
exec python3 -m uvicorn app.main:app --app-dir backend --host 0.0.0.0 --port "${PORT:-8000}"
