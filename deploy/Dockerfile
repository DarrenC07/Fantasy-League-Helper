# Fantasy League Helper: one container running scripts/scheduler.py (alerts, game-night runs, morning report).
# Read-only toward ESPN. Secrets come from the environment (env_file), never from the image.
#   docker compose -f deploy/docker-compose.yml up -d --build
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=America/New_York
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core core
COPY agents agents
COPY engine engine
COPY scripts scripts
COPY league.example.toml .
# State lives in volumes so a rebuild keeps it: cache/ (seen ids, snapshots, run state) and reports/ (personal data).
VOLUME ["/app/cache", "/app/reports"]
CMD ["python", "scripts/scheduler.py"]
