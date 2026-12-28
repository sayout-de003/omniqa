# Browser, API and repository-analysis worker. Its environment holds one worker token and no other credential.
# The stage `repair-worker` adds Docker's client. It repeats scenarios on a patched copy, so it needs the browser too.
FROM docker:29-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439 AS docker

FROM mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2 AS worker
RUN apt-get update && apt-get install -y --no-install-recommends git python3-venv && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN python3 -m venv /opt/omniqa
COPY infrastructure/constraints.txt pyproject.toml ./
COPY packages packages
COPY backend backend
COPY workers workers
# Workers never import the control plane, so it is removed from the image.
RUN /opt/omniqa/bin/pip install --no-cache-dir -c constraints.txt '.[worker]' \
 && rm -rf /src /opt/omniqa/lib/python3.12/site-packages/omniqa \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin omniqa
WORKDIR /home/omniqa
ENV PATH=/opt/omniqa/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/omniqa
USER 10001
CMD ["python", "-m", "omniqa_worker"]

FROM worker AS repair-worker
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY infrastructure/ci/check_sandbox.py /opt/omniqa/check_sandbox.py

FROM worker AS web-worker
