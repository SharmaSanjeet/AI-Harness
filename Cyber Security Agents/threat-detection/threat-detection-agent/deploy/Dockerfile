# ThreatLens — production container image (see DEPLOYMENT.md).
# Build from the project root:  docker build -f deploy/Dockerfile .

FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY normalize.py store.py rules.py anomaly.py detect.py search.py enrich.py seed.py app.py ./
COPY static/ static/
COPY rules/ rules/
COPY allow/ allow/
COPY data/ data/

# Non-root; durable state lives on the /data volume (TL_DB_PATH), not in /app.
RUN useradd --system --uid 10001 --no-create-home threatlens \
    && mkdir -p /data \
    && chown -R threatlens:threatlens /app /data
USER threatlens

ENV TL_DB_PATH=/data/threatlens.db

EXPOSE 8104

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8104/health', timeout=4).status==200 else 1)"

# Behind a reverse proxy: trust X-Forwarded-* headers from any local proxy hop.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8104", \
     "--workers", "2", "--proxy-headers", "--forwarded-allow-ips", "*"]
