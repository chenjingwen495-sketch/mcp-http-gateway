ARG PYTHON_IMAGE=python:3.11-slim
FROM ${PYTHON_IMAGE}

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GATEWAY_DATA_DIR=/data \
    GATEWAY_PORT=8787 \
    GATEWAY_BIZ_WORKERS=3

WORKDIR /app

COPY scripts/requirements-mcp.txt /app/scripts/requirements-mcp.txt
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r /app/scripts/requirements-mcp.txt

COPY mcp-http-gateway.py admin.html /app/
COPY scripts/ /app/scripts/

RUN mkdir -p /data

EXPOSE 8787
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=4)"

CMD ["python", "-u", "/app/mcp-http-gateway.py"]
