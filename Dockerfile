FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements-worker.txt .
RUN pip install -r requirements-worker.txt

COPY worker.py analyze_finish.py score_race.py scoring_rules.py beercam_common.py \
     firestore_store.py rules.json ./

# One process, many threads: requests spend their time waiting on Gemini and Firestore.
# --timeout 0 leaves the time limit to Cloud Run (300 s, set in Terraform).
CMD exec gunicorn --bind ":${PORT:-8080}" --workers 1 --threads 8 --timeout 0 worker:app
