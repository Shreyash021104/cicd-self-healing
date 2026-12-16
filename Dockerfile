# The deployer itself: control plane + dashboard (8097) and traffic proxy (8098).
# Replicas run inside this container as child processes, so your app's runtime
# must exist in the image. This image has Python 3.12, which covers Python apps
# and static binaries; for other runtimes, build FROM this image and add yours.
#
#   docker compose up            # see compose.yaml
#
# Stage 1 installs dependencies; stage 2 is a slim runtime without build tooling.

# ── Stage 1: build/install dependencies ────────────────────────────────────
FROM python:3.15-slim AS builder
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Stage 2: slim runtime ──────────────────────────────────────────────────
FROM python:3.15-slim
WORKDIR /app
COPY --from=builder /install /usr/local
COPY app ./app
COPY examples ./examples

# Run as an unprivileged user; /data holds the SQLite history, the live-replica record
# and the release copies of your app that rollback uses.
RUN useradd --create-home --uid 10001 deployer \
 && mkdir -p /data && chown deployer:deployer /data
USER deployer
VOLUME ["/data"]

# Inside the container both servers listen on all interfaces so Docker can publish
# them. compose.yaml publishes them on 127.0.0.1 only; set DEPLOY_API_TOKEN before
# publishing the control API anywhere else.
ENV API_HOST=0.0.0.0 \
    PROXY_HOST=0.0.0.0 \
    DATABASE_URL=sqlite:////data/deploy.db \
    RELEASES_DIR=/data/releases \
    PYTHONUNBUFFERED=1
EXPOSE 8097 8098

HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8097/api/status').status==200 else 1)"

CMD ["python", "-m", "app", "api"]
