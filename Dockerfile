
FROM python:3.11-slim

# Install required dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    wget \
    tar \
    && rm -rf /var/lib/apt/lists/*

# Download and install Stockfish
RUN set -eux; \
    RELEASE_JSON="$(curl -fsSL \
      https://api.github.com/repos/official-stockfish/Stockfish/releases/latest)"; \
    DOWNLOAD_URL="$(python -c 'import json,sys; d=json.load(sys.stdin); assets=d.get("assets",[]); matches=[a["browser_download_url"] for a in assets if "ubuntu-x86-64" in a["name"].lower() and a["name"].endswith(".tar")]; print(matches[0] if matches else "")' <<EOF \
$RELEASE_JSON \
EOF
    )"; \
    if [ -z "$DOWNLOAD_URL" ]; then \
      echo "ERROR: No compatible Stockfish release found"; \
      exit 1; \
    fi; \
    echo "Downloading Stockfish: $DOWNLOAD_URL"; \
    mkdir -p /tmp/stockfish; \
    curl -fL "$DOWNLOAD_URL" -o /tmp/stockfish/archive.tar; \
    tar -xf /tmp/stockfish/archive.tar -C /tmp/stockfish; \
    SF_BIN="$(find /tmp/stockfish -type f -name 'stockfish*' | head -n 1)"; \
    if [ -z "$SF_BIN" ]; then \
      echo "ERROR: Stockfish executable not found"; \
      exit 1; \
    fi; \
    install -m 755 "$SF_BIN" /usr/local/bin/stockfish; \
    rm -rf /tmp/stockfish

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY stockfish_server.py .

ENV STOCKFISH_PATH=/usr/local/bin/stockfish
ENV HOST=0.0.0.0
ENV PORT=10000
ENV THREADS=1
ENV HASH=128
ENV PYTHONUNBUFFERED=1

EXPOSE 10000

CMD ["gunicorn", "--bind", "0.0.0.0:10000", "--workers", "1", "--threads", "4", "--timeout", "120", "stockfish_server:app"]
