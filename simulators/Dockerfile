# One recipe for both simulators; SIMULATOR picks the package to run.
FROM ghcr.io/astral-sh/uv:0.13.17 AS uv

FROM python:3.12.16-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PATH="/app/.venv/bin:$PATH"

# Dependencies come first, so a code change doesn't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY simulators/ simulators/

ARG SIMULATOR
ENV SIMULATOR=${SIMULATOR}
RUN useradd --no-create-home app
USER app

HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
CMD ["sh", "-c", "exec uvicorn --factory simulators.${SIMULATOR}.app:create_app --host 0.0.0.0 --port 8000"]
