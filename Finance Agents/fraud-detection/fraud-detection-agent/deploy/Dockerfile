# FraudLens — production container image (see DEPLOYMENT.md).
# Build from the project root:  docker build -f deploy/Dockerfile .

FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Train the scoring model at build time so containers start warm (deterministic,
# seed 42). The runtime bootstrap in scoring.ensure_artifacts() covers source runs.
COPY data_prep.py features.py rules.py train.py ./
RUN mkdir -p data model && python data_prep.py && python train.py

COPY scoring.py fraud_db.py main.py ./
COPY static/ static/

# Non-root; durable state lives on the /data volume (FRAUD_DB_PATH), not in /app.
RUN useradd --system --uid 10001 --no-create-home fraudlens \
    && mkdir -p /data \
    && chown -R fraudlens:fraudlens /app /data
USER fraudlens

ENV FRAUD_DB_PATH=/data/fraud.db

EXPOSE 8084

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8084/health', timeout=4).status==200 else 1)"

# Behind a reverse proxy: trust X-Forwarded-* headers from any local proxy hop.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8084", \
     "--workers", "2", "--proxy-headers", "--forwarded-allow-ips", "*"]
