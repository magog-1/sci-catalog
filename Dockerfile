FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY alembic.ini pyproject.toml .gitignore ./
COPY .github ./.github
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts
COPY tests ./tests
COPY demo ./demo

RUN useradd --create-home appuser \
    && mkdir -p /app/storage /app/backups \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "python -m app.wait_for_dependencies && alembic upgrade head && exec uvicorn app.main:app --host ${APP_HOST:-0.0.0.0} --port 8000"]
