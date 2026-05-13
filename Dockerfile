FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml .
RUN pip install --no-cache-dir .

COPY mcp_portainer ./mcp_portainer

ARG GIT_SHA=dev
ARG GIT_TAG=dev
ENV GIT_SHA=$GIT_SHA
ENV GIT_TAG=$GIT_TAG

CMD ["mcp-portainer"]
