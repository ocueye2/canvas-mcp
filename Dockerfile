# Canvas MCP v0.2 — single-container Flask app, production-ready:
# gunicorn (not the Flask dev server), non-root user, healthcheck.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CANVAS_DATA_DIR=/app/data \
    ENV=production \
    PORT=8099

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd -r app && useradd -r -g app app \
    && mkdir -p /app/data && chown -R app:app /app

COPY app.py core.py mcp_stdio.py ./
COPY static ./static
COPY templates ./templates
RUN chown -R app:app /app

USER app
VOLUME ["/app/data"]
EXPOSE 8099
# No curl in slim — healthcheck via the stdlib.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8099/health', timeout=4)"
CMD ["gunicorn", "--bind", "0.0.0.0:8099", "--workers", "2", "--threads", "4", "--timeout", "120", "app:app"]
