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

CMD ["python", "-m", "transform_agent", "serve", "--host", "0.0.0.0", "--port", "8787", "--registry", "/tmp/transform-agent/registry.json", "--episodes", "/tmp/transform-agent/episodes.jsonl"]
