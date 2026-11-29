FROM python:3.13-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# Claude Code, for HORAE_LLM_BACKEND=claude-code. Build with
# --build-arg CLAUDE_CODE=0 to leave it out.
ARG CLAUDE_CODE=1
RUN if [ "$CLAUDE_CODE" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm \
      && npm install -g @anthropic-ai/claude-code \
      && rm -rf /var/lib/apt/lists/* /root/.npm; \
    fi

ENV HORAE_DATA_DIR=/data
VOLUME /data
EXPOSE 8750 5514/udp 5514/tcp

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8750/healthz', timeout=3)"

CMD ["horae", "serve"]
