"""Runtime configuration for the order-dependency minimizer web app.

Values come from environment variables so the same image can be used for
different test trees.  All paths are resolved against the host/container
working directory unless an absolute path is supplied.
"""
from __future__ import annotations

import os
from pathlib import Path


def _path(env_name: str, default: str) -> Path:
    raw = os.environ.get(env_name, default)
    p = Path(raw)
    return p if p.is_absolute() else Path.cwd() / p


# Root directory of the unittest test tree the user wants to investigate.
TEST_ROOT: Path = _path("DDM_TEST_ROOT", "samples/pollution")

# File name pattern used when discovering test modules under TEST_ROOT.
TEST_PATTERN: str = os.environ.get("DDM_TEST_PATTERN", "test_*.py")

# SQLite database holding jobs and run records.
DB_PATH: Path = _path("DDM_DB_PATH", "data/minimizer.db")

# Default value shown in the "max attempts" field on the new-job form.
DEFAULT_MAX_ATTEMPTS: int = int(os.environ.get("DDM_DEFAULT_MAX_ATTEMPTS", "30"))

# Per-run hard limits (seconds).
DEFAULT_TIMEOUT: int = int(os.environ.get("DDM_RUN_TIMEOUT", "60"))

# How often the job page polls for progress (milliseconds).
POLL_INTERVAL_MS: int = int(os.environ.get("DDM_POLL_INTERVAL_MS", "1500"))

# Path of the in-container runner script (shipped with the image).
RUNNER_SCRIPT: Path = Path(__file__).resolve().parent / "runner.py"
