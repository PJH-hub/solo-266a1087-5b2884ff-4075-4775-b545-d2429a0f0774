#!/usr/bin/env bash
# Local (non-Docker) convenience runner.
# Usage: ./run-local.sh [flask|gunicorn]
set -euo pipefail
cd "$(dirname "$0")"

export DDM_TEST_ROOT="${DDM_TEST_ROOT:-samples/pollution}"
export DDM_DB_PATH="${DDM_DB_PATH:-data/minimizer.db}"
export PYTHONPATH="${PYTHONPATH:-}:$(pwd)"

MODE="${1:-flask}"
if [[ "${MODE}" == "gunicorn" ]]; then
  exec gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 wsgi:app
else
  exec python -m flask --app wsgi:app run --host 0.0.0.0 --port 8000
fi
