FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_TRANSPORT=http \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY auth.py db.py main.py ./
COPY skills/ ./skills/

EXPOSE 8000

CMD ["sh", "-c", "python main.py --transport http --host 0.0.0.0 --port ${PORT:-8000} --path /mcp"]
