FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr tesseract-ocr-eng tesseract-ocr-urd \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

ENV FLASHRANK_CACHE_DIR=/app/flashrank-models \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

# copy dependency files first (better layer caching)
COPY pyproject.toml uv.lock ./

# install dependencies
RUN uv sync --frozen --no-dev
RUN .venv/bin/python -c 'import os; from flashrank import Ranker; Ranker(cache_dir=os.environ["FLASHRANK_CACHE_DIR"])'

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

# Copied files can inherit owner-only permissions from the release checkout.
# Keep the source root-owned and readable by the unprivileged API and worker.
RUN find app alembic -type d -exec chmod 0755 {} + \
    && find app alembic -type f -exec chmod 0644 {} + \
    && chmod 0644 alembic.ini pyproject.toml uv.lock \
    && groupadd --gid 10001 folio \
    && useradd --uid 10001 --gid folio --create-home folio \
    && install -d -o folio -g folio -m 0750 /app/uploads

USER folio
ENV HOME=/home/folio

# Check the files as the runtime user before publishing the image.
RUN test -r alembic.ini && test -r pyproject.toml && test -r uv.lock \
    && .venv/bin/python -B -c "import app.models.user" \
    && .venv/bin/alembic heads

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
