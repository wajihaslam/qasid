# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv/qasid

RUN groupadd --system --gid 10001 qasid \
    && useradd --system --uid 10001 --gid qasid --home-dir /srv/qasid --shell /usr/sbin/nologin qasid

WORKDIR /srv/qasid

# The base image's pip has known vulnerabilities (pip-audit); ship a current one.
RUN python -m pip install --upgrade pip

# Install dependencies first so code changes do not invalidate this layer.
COPY pyproject.toml README.md ./
RUN mkdir app && touch app/__init__.py \
    && pip install . \
    && pip uninstall -y qasid \
    && rm -rf app build *.egg-info

COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY seeds ./seeds


# Test image: docker build --target test -t qasid-test . && docker run --rm qasid-test
FROM base AS test
RUN pip install ".[dev]"
COPY tests ./tests
COPY docs ./docs
RUN chown -R qasid:qasid /srv/qasid
USER qasid
CMD ["sh", "-c", "ruff check . && pytest -q"]


FROM base AS runtime
USER qasid
EXPOSE 8000 8001
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
