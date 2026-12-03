# One image for every Sortyard service; the Deployment's command picks the entry point
# (sortyard-api, sortyard-kernel, sortyard-worker, ...). It is also the base of a lane's
# worker image: the three containers of a worker Job run `sortyard-worker`, which needs git.
# No agent is in this image. A worker image is this image plus the agent command the
# deployment configures (README, "Worker image"; replica/worker/Dockerfile is an example).

# The console bundle is a build output, not in git (SY-DEC-030): built here from console/ and
# the catalog schema it imports, into src/sortyard/console/static, which the Python stage
# installs as package data. Node is pinned to the version the console is built with in CI.
FROM node:24.22.3-slim@sha256:873f586f3794f52281bd039bf02c048a0be08fde619338f9941bad1eb6b34530 AS console
WORKDIR /build/console
COPY console/package.json console/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY console ./
COPY spec/console-catalog.schema.json /build/spec/
RUN npm run build

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# git: what `sortyard-worker` clones and pushes with (over https, hence the CA certificates).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY pyproject.toml MANIFEST.in README.md LICENSE.md LICENSE-APACHE NOTICE ./
COPY src ./src
COPY --from=console /build/src/sortyard/console/static ./src/sortyard/console/static
RUN pip install . && rm -rf /src

WORKDIR /
USER 10001
EXPOSE 8080
CMD ["sortyard-api"]
