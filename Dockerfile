FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    RRA_HOST=0.0.0.0 \
    RRA_PORT=8000 \
    RRA_DB_PATH=/app/data/recycled_resin_ab.sqlite3 \
    RRA_POLICY_PATH=/app/configs/ortho_policy.json \
    RRA_GUARD_PATH=/app/configs/guard_thresholds.json

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"]

CMD ["python3", "-m", "recycled_resin_ab.server"]
