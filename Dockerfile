# Canvas MCP v0.1 — single-container Flask app
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CANVAS_DATA_DIR=/app/data \
    PORT=8099

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py core.py mcp_stdio.py ./
COPY static ./static
COPY templates ./templates

VOLUME ["/app/data"]
EXPOSE 8099
CMD ["python", "app.py"]
