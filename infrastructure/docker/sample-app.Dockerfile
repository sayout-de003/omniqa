# Target for trying OmniQA. It has known defects: keep it off any network you care about.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY stockroom stockroom
USER 10001
ENV STOCKROOM_DB=/tmp/stockroom.db
EXPOSE 8600
CMD ["uvicorn", "stockroom.main:app", "--host", "0.0.0.0", "--port", "8600"]
