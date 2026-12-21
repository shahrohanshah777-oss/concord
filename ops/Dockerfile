FROM ghcr.io/astral-sh/uv:0.13.17 AS uv

FROM python:3.12.16-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PATH="/app/.venv/bin:$PATH"

# Dependencies come first, so a code change doesn't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md LICENSE ./
COPY src/ src/
COPY docs/runbook.md docs/runbook.md
COPY migrations/ migrations/
RUN uv sync --frozen --no-dev

# Folders the AI layer writes to: downloaded embedding models, and documents dropped in for intake.
RUN useradd --no-create-home --uid 1000 app && mkdir /models /inbox && chown app /models /inbox
USER app

# Our own log line per webhook replaces uvicorn's access log.
CMD ["uvicorn", "--factory", "concord.ingress.app:create_app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
