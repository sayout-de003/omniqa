# API, control worker and migrations; the stage `backup` adds PostgreSQL's client tools. Build from the repository root.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
WORKDIR /src
RUN python -m venv /opt/omniqa
COPY infrastructure/constraints.txt pyproject.toml ./
COPY packages packages
COPY backend backend
COPY workers workers
RUN /opt/omniqa/bin/pip install --no-cache-dir -c constraints.txt .

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime
# xmlsec1 checks the signatures of SAML single sign-on. The fonts are for PDF reports.
RUN apt-get update && apt-get install -y --no-install-recommends xmlsec1 fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin omniqa \
 && install -d -o omniqa -g omniqa /data
COPY --from=build /opt/omniqa /opt/omniqa
COPY backend/alembic.ini /app/backend/alembic.ini
COPY backend/migrations /app/backend/migrations
WORKDIR /app
ENV PATH=/opt/omniqa/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
EXPOSE 8400

FROM runtime AS backup
USER root
# pg_dump must have the server's major version, which Debian does not package.
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-common ca-certificates \
 && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
 && apt-get install -y --no-install-recommends postgresql-client-16 && rm -rf /var/lib/apt/lists/* \
 && install -d -o omniqa -g omniqa /backups /work
USER 10001
ENV TMPDIR=/work
ENTRYPOINT ["python", "-m", "omniqa.ops.backup"]

FROM runtime AS control-plane
# Live event streams never end by themselves, so waiting for connections has a limit.
CMD ["uvicorn", "omniqa.core.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8400", "--timeout-graceful-shutdown", "20"]
