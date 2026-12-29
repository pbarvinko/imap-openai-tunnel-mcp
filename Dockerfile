FROM python:3.14-slim

ARG VERSION=dev
ARG REVISION=unknown
ARG SOURCE_URL=https://github.com/pbarvinko/imap-openai-tunnel-mcp
LABEL org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN python -m pip install --no-cache-dir .

USER 10001:10001
CMD ["imap-mcp"]
