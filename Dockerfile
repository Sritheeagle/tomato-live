FROM ghcr.io/astral-sh/uv:0.9.18 AS uv
FROM python:3.12-slim
WORKDIR /srv
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv --mount=type=bind,target=/src --mount=type=secret,id=ca \
    set -e; if [ -f /run/secrets/ca ]; then export SSL_CERT_FILE=/run/secrets/ca; fi; \
    cp -r /src/app /src/migrations /src/alembic.ini /src/uv.lock /src/pyproject.toml .; \
    uv sync --no-cache --no-dev --frozen --no-install-project; chmod -R a+rX /srv; useradd -u 10001 tomato
ENV PATH="/srv/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
USER tomato
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--no-access-log"]
