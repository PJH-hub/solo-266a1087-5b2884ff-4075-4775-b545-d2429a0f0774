#!/usr/bin/env bash
# Faithful local stand-in for `docker compose up --build`:
# same image CMD (gunicorn flags), same bind port 8000, same env values as
# docker-compose.yml; only DDM_DB_PATH points at a local "volume" directory
# because this sandbox has no Docker daemon and cannot create /data as uid node.
set -euo pipefail
cd /workspace
VOL=/tmp/ddm-demo/vol-compose
EVID=/tmp/ddm-demo/evidence
rm -rf "$VOL"; mkdir -p "$VOL"

HOME=/home/node PATH="/usr/local/bin:/usr/bin:/bin:/home/node/.local/bin" \
PYTHONPATH=/workspace PYTHONUNBUFFERED=1 \
DDM_TEST_ROOT=/workspace/samples/pollution \
DDM_TEST_PATTERN='test_*.py' \
DDM_DB_PATH="$VOL/minimizer.db" \
DDM_DEFAULT_MAX_ATTEMPTS=30 \
DDM_RUN_TIMEOUT=60 \
DDM_POLL_INTERVAL_MS=1000 \
setsid /usr/bin/python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 \
  --timeout 120 wsgi:app >"$EVID/compose-like-server.log" 2>&1 &
SRV_PID=$!
# Server runs in its own session/process group (setsid); kill the whole group.
trap 'kill -9 -"$SRV_PID" 2>/dev/null || kill -9 "$SRV_PID" 2>/dev/null || true' EXIT

for i in $(seq 1 60); do
  if curl -sf -o /dev/null http://127.0.0.1:8000/; then echo "index 200 after ${i}x0.5s"; break; fi
  sleep 0.5
done

echo "--- compose healthcheck target (urllib GET /) ---"
curl -s -o /dev/null -w "GET / -> HTTP %{http_code}\n" http://127.0.0.1:8000/

LOC=$(curl -s -o /dev/null -w '%{redirect_url}' -X POST http://127.0.0.1:8000/jobs \
  --data-urlencode 'target=tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account' \
  --data-urlencode 'prefixes_order=tests.test_a_noise.TestNoise.test_01_sanity,tests.test_a_noise.TestNoise.test_02_string_ops,tests.test_a_noise.TestNoise.test_03_resets_own_state,tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment,tests.test_c_account.TestAccountCreation.test_05_creates_account' \
  --data-urlencode 'max_attempts=40' \
  --data-urlencode 'timeout_seconds=30')
echo "POST redirect: $LOC"
JID="${LOC##*/}"

for i in $(seq 1 120); do
  ST=$(python3 - <<PY
import sqlite3
c=sqlite3.connect('$VOL/minimizer.db')
print(c.execute('select status from jobs where id=$JID').fetchone()[0])
PY
)
  echo "poll $i: $ST"
  case "$ST" in reproduced|not_reproduced|inconclusive|budget_exhausted|failed) break;; esac
  sleep 0.5
done

curl -s "http://127.0.0.1:8000/jobs/$JID" -o "$EVID/compose-like-job-page.html"
echo "--- page highlights ---"
grep -o '任务 #'"$JID"'[^<]*' "$EVID/compose-like-job-page.html" | head -1
grep -c '单删验证已完成（2/2）' "$EVID/compose-like-job-page.html" | sed 's/^/verify-badge matches: /'
grep -o 'pill reproduced">reproduced' "$EVID/compose-like-job-page.html" | head -1
python3 - <<PY
import sqlite3, json
c=sqlite3.connect('$VOL/minimizer.db'); c.row_factory=sqlite3.Row
j=c.execute('select * from jobs where id=$JID').fetchone()
print('final status:', j['status'])
print('shortest:', json.loads(j['shortest_json']))
print('attempts:', c.execute('select count(*) from attempts where job_id=$JID').fetchone()[0])
print('workdir root exists under volume:', __import__('pathlib').Path('$VOL/workdirs').exists())
PY
echo "COMPOSE-LIKE SMOKE DONE"
