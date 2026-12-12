
FROM python:3.11-slim

# Install Stockfish and system dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    stockfish \
    ca-certificates \
    curl \
    && ln -sf /usr/games/stockfish /usr/local/bin/stockfish \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy server
COPY stockfish_server.py .

# Environment configuration
ENV STOCKFISH_PATH=/usr/local/bin/stockfish
ENV HOST=0.0.0.0
ENV PORT=10000
ENV THREADS=1
ENV HASH=128
ENV PYTHONUNBUFFERED=1

EXPOSE 10000

CMD ["gunicorn", "--bind", "0.0.0.0:10000", "--workers", "1", "--threads", "4", "--timeout", "120", "stockfish_server:app"]

CMD ["gunicorn", "--bind", "0.0.0.0:10000", "--workers", "1", "--threads", "4", "--timeout", "120", "stockfish_server:app"]
