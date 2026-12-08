FROM python:3.13-slim

RUN groupadd --gid 10001 transformagent \
    && useradd --uid 10001 --gid 10001 --create-home transformagent

WORKDIR /app
COPY pyproject.toml README.md ./
COPY transform_agent ./transform_agent
COPY examples ./examples

ENV TRANSFORM_AGENT_TOKEN=""
ENV TRANSFORM_AGENT_HOME=/tmp/transform-agent
RUN mkdir -p /tmp/transform-agent && chown -R transformagent:transformagent /tmp/transform-agent

USER 10001:10001
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=4).read()" || exit 1

CMD ["sh", "-c", "python3 -m transform_agent add-candidate --skill examples/customer_normalizer.v1.json --registry /tmp/transform-agent/registry.json >/dev/null 2>&1 || true; python3 -m transform_agent promote --skill-id customer-normalizer --version 1.0.0 --registry /tmp/transform-agent/registry.json >/dev/null 2>&1 || true; exec python3 -m transform_agent serve --host 0.0.0.0 --port 8787 --registry /tmp/transform-agent/registry.json --episodes /tmp/transform-agent/episodes.jsonl"]
