# API, control worker and migrations. Build from the repository root.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
WORKDIR /src
RUN python -m venv /opt/omniqa
COPY infrastructure/constraints.txt pyproject.toml ./
COPY packages packages
COPY backend backend
COPY workers workers
RUN /opt/omniqa/bin/pip install --no-cache-dir -c constraints.txt .

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin omniqa \
 && install -d -o omniqa -g omniqa /data
COPY --from=build /opt/omniqa /opt/omniqa
COPY backend/alembic.ini /app/backend/alembic.ini
COPY backend/migrations /app/backend/migrations
WORKDIR /app
ENV PATH=/opt/omniqa/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
EXPOSE 8400
CMD ["uvicorn", "omniqa.core.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8400"]
