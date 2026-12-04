"""Flask web application + background worker thread."""
from __future__ import annotations

import json
import threading
import time

from flask import Flask, abort, redirect, render_template, request, url_for

from . import config, database, discovery, engine

worker_started = False
_worker_lock = threading.Lock()


def _worker_loop() -> None:
    while True:
        try:
            job = database.next_queued_job()
            if job is None:
                time.sleep(0.5)
                continue
            engine.process_job(job)
        except Exception as exc:  # never let the worker die silently
            print(f"[worker] unexpected error: {exc!r}", flush=True)
            time.sleep(1.0)


def ensure_worker() -> None:
    global worker_started
    with _worker_lock:
        if not worker_started:
            threading.Thread(target=_worker_loop, name="ddm-worker",
                             daemon=True).start()
            worker_started = True


def create_app() -> Flask:
    app = Flask(__name__)
    database.init_db()
    ensure_worker()

    @app.route("/")
    def index():
        test_ids = discovery.discover_test_ids()
        jobs = [_job_view(j) for j in database.list_jobs()]
        return render_template(
            "index.html", test_ids=test_ids, jobs=jobs,
            default_max=config.DEFAULT_MAX_ATTEMPTS,
            default_timeout=config.DEFAULT_TIMEOUT,
            test_root=str(config.TEST_ROOT),
        )

    @app.route("/jobs", methods=["POST"])
    def create_job():
        target = (request.form.get("target") or "").strip()
        prefixes = _parse_ordered_prefixes(request.form.get("prefixes_order", ""))
        try:
            max_attempts = int(request.form.get("max_attempts", ""))
            timeout_seconds = int(request.form.get("timeout_seconds", ""))
        except ValueError:
            abort(400, "max_attempts / timeout must be integers")
        if not target:
            abort(400, "target test id is required")
        if not (1 <= max_attempts <= 500):
            abort(400, "max_attempts must be between 1 and 500")
        if not (1 <= timeout_seconds <= 3600):
            abort(400, "timeout must be between 1 and 3600 seconds")
        if target in prefixes:
            abort(400, "target must not also be listed as a prefix")
        known = set(discovery.discover_test_ids())
        unknown = [x for x in [*prefixes, target] if x not in known]
        if unknown:
            abort(400, "unknown test ids: " + ", ".join(unknown))
        job_id = database.create_job(target, prefixes, max_attempts,
                                     timeout_seconds)
        return redirect(url_for("job_detail", job_id=job_id))

    @app.route("/jobs/<int:job_id>")
    def job_detail(job_id: int):
        job = database.get_job(job_id)
        if job is None:
            abort(404)
        attempts = [_attempt_view(a) for a in database.list_attempts(job_id)]
        return render_template(
            "job.html", job=_job_view(job), attempts=attempts,
            poll_ms=config.POLL_INTERVAL_MS,
        )

    @app.route("/jobs/<int:job_id>/attempts/<int:attempt_id>/output")
    def attempt_output(job_id: int, attempt_id: int):
        for row in database.list_attempts(job_id):
            if row["id"] == attempt_id:
                return (row["output"] or "", 200,
                        {"Content-Type": "text/plain; charset=utf-8"})
        abort(404)

    return app


def _parse_ordered_prefixes(raw: str) -> list[str]:
    seen = set()
    ordered = []
    for item in raw.split(","):
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _job_view(row) -> dict:
    view = dict(row)
    view["prefixes"] = json.loads(row["prefixes_json"])
    view["shortest"] = json.loads(row["shortest_json"]) if row["shortest_json"] else None
    view["baseline_fingerprint"] = (
        json.loads(row["baseline_fingerprint_json"])
        if row["baseline_fingerprint_json"] else None
    )
    view["verification"] = (
        json.loads(row["verification_json"]) if row["verification_json"] else None
    )
    return view


def _attempt_view(row) -> dict:
    view = dict(row)
    view["sequence"] = json.loads(row["sequence_json"])
    view["fingerprint"] = (
        json.loads(row["fingerprint_json"]) if row["fingerprint_json"] else None
    )
    return view
