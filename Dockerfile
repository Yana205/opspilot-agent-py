# syntax=docker/dockerfile:1

# ---- build stage: resolve and install dependencies with uv ------------------
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Dependencies first: this layer is rebuilt only when the lock file changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# Then the application itself, installed into the same virtual environment.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ---- runtime stage: only Python and the virtual environment -------------------
FROM python:3.12-slim AS runtime

# A numeric, non-root user. Kubernetes can only enforce runAsNonRoot on a numeric uid.
RUN groupadd --gid 1001 app && useradd --uid 1001 --gid app --no-create-home --shell /usr/sbin/nologin app

# The app runs from the virtual environment built above and never installs anything at run time,
# so the base image's own pip is removed: fewer packages to patch and to scan.
RUN python -m pip uninstall --yes pip

COPY --from=build --chown=app:app /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LLM_PROVIDER=mock \
    SQLITE_PATH=/tmp/opspilot-checkpoints.sqlite

USER 1001:1001
WORKDIR /app
EXPOSE 8000

# No curl in a slim image: the standard library is enough for a health check.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]

CMD ["opspilot", "serve", "--host", "0.0.0.0", "--port", "8000"]
