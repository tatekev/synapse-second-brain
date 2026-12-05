FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY tests ./tests

# Your brain lives here. Mount a volume on it or you WILL lose it on redeploy.
ENV SYNAPSE_DATA_DIR=/data
VOLUME ["/data"]

ENV PORT=8080
ENV TZ=America/Chicago
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD curl -fsS http://localhost:${PORT}/healthz || exit 1

# 2 workers, threaded. Each worker starts a scheduler thread, but a file lock in
# app/scheduler.py lets only one run jobs. SQLite WAL handles the concurrency fine at
# personal scale.
CMD gunicorn -w 2 --threads 8 -b 0.0.0.0:${PORT} --timeout 180 app.main:app
