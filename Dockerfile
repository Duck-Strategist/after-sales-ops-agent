# After-Sales Ops Agent — one image for the API and the Streamlit console (SPEC §13.1).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    AFTERSALES_ROOT=/app

WORKDIR /app

# Dependencies first (cached layer): runtime + ui group, no dev tools.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-default-groups --group ui --no-install-project

# Project (non-editable install; config / seed / ui resolved via AFTERSALES_ROOT).
COPY CLAUDE.md ./
COPY src ./src
COPY config ./config
COPY data/generate.py ./data/generate.py
COPY eval/seed ./eval/seed
COPY ui ./ui
RUN uv sync --frozen --no-default-groups --group ui --no-editable

# Deterministic golden.db (same seed as SPEC §14); the runtime DB is created from it.
RUN python data/generate.py --seed 20261031 --out data/golden.db \
        --seed-tickets /tmp/seed.jsonl --extra-tickets /tmp/extra.jsonl \
    && cmp /tmp/seed.jsonl eval/seed/tickets.jsonl

# Run unprivileged. The runtime DB lives in /app/var (bind-mounted by compose); on Linux
# hosts set APP_UID/APP_GID in compose to the owner of ./var.
RUN groupadd --system --gid 10001 app     && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home app     && mkdir -p /app/var && chown app:app /app/var
USER app

EXPOSE 8000 8501
