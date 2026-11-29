FROM python:3.12-slim

WORKDIR /app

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

# Match the ownership expected by both production app services.
RUN groupadd --gid 10001 folio \
    && useradd --uid 10001 --gid folio --create-home folio \
    && install -d -o folio -g folio -m 0750 /app/uploads

USER folio
ENV HOME=/home/folio

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
