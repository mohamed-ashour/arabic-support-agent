# The agent service. Standard library only, so no dependency install step.
FROM python:3.12.11-slim-bookworm

# uid and gid 10001: the host's secret files are root:agent (gid 10001) mode 640, and
# Compose bind-mounts them into /run/secrets with those host permissions.
RUN groupadd --system --gid 10001 agent && useradd --system --uid 10001 --gid 10001 --home-dir /app agent
WORKDIR /app
COPY agent/ agent/

# The deploy passes the exact commit, so /healthz, every log record and the digest name it.
ARG AGENT_VERSION=dev
LABEL com.example.support-agent.version=$AGENT_VERSION
USER agent
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AGENT_VERSION=$AGENT_VERSION
EXPOSE 8080
# start-interval makes a fresh container report healthy within seconds, which the deploy waits on.
HEALTHCHECK --interval=30s --timeout=3s --retries=3 --start-period=30s --start-interval=2s \
  CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status != 200)"
CMD ["python", "-m", "agent.service"]
