FROM python:3.13-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

ENV HORAE_DATA_DIR=/data
VOLUME /data
EXPOSE 8750 5514/udp 5514/tcp

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8750/healthz', timeout=3)"

CMD ["horae", "serve"]
