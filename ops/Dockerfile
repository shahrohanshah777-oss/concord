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
COPY migrations/ migrations/
RUN uv sync --frozen --no-dev

RUN useradd --no-create-home app
USER app

# Our own log line per webhook replaces uvicorn's access log.
CMD ["uvicorn", "--factory", "concord.ingress.app:create_app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
