FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DDM_DB_PATH=/data/minimizer.db \
    DDM_TEST_ROOT=/workspace/samples/pollution

WORKDIR /workspace

COPY requirements.txt /workspace/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app /workspace/app
COPY samples /workspace/samples
COPY wsgi.py /workspace/wsgi.py

# SQLite database and per-attempt temporary working directories live here.
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# Single worker: the minimization worker thread and the SQLite queue live
# inside this one process.  Threads serve concurrent page requests.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "--timeout", "120", "wsgi:app"]
