
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tar \
    ca-certificates \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

# Download official Stockfish 19 for Linux x86-64
RUN set -eux; \
    mkdir -p /opt/stockfish; \
    curl -fL \
      "https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz" \
      -o /tmp/stockfish.tar.gz; \
    tar -xzf /tmp/stockfish.tar.gz -C /opt/stockfish; \
    SF_BIN="$(find /opt/stockfish -type f -name 'stockfish*' ! -name '*.nnue' | head -n 1)"; \
    if [ -z "$SF_BIN" ]; then \
      echo "ERROR: Stockfish executable not found"; \
      find /opt/stockfish -type f; \
      exit 1; \
    fi; \
    chmod +x "$SF_BIN"; \
    ln -sf "$SF_BIN" /usr/local/bin/stockfish; \
    rm /tmp/stockfish.tar.gz; \
    echo "Stockfish 19 installed"; \
    printf 'uci\nquit\n' | /usr/local/bin/stockfish 2>&1 | grep -m1 'Stockfish 19'

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY stockfish_server.py .

# Keep neural network files available to the engine
RUN find /opt/stockfish -type f -name '*.nnue' \
    -exec cp {} /app/ \;

ENV STOCKFISH_PATH=/usr/local/bin/stockfish
ENV HOST=0.0.0.0
ENV PORT=10000
ENV THREADS=1
ENV HASH=128
ENV PYTHONUNBUFFERED=1

EXPOSE 10000

CMD ["gunicorn", "--bind", "0.0.0.0:10000", "--workers", "1", "--threads", "4", "--timeout", "120", "stockfish_server:app"]
