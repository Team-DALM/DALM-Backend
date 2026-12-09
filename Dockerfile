FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

RUN addgroup --system dalm && adduser --system --ingroup dalm dalm

COPY --chmod=644 pyproject.toml README.md ./
COPY --chown=root:dalm --chmod=750 app ./app
COPY --chown=root:dalm --chmod=750 scripts ./scripts
COPY --chmod=644 alembic.ini ./
COPY --chmod=755 alembic ./alembic

RUN pip install --upgrade pip && pip install .

USER dalm

EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
