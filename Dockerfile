FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends wget tar ca-certificates curl && rm -rf /var/lib/apt/lists/*

# Download the official Stockfish 19 Linux binary instead of Debian's older apt package
RUN HOST_API="https://github.com" \
    && PATH_API="/repos/official-stockfish/Stockfish/releases/tags/sf_19" \
    && URL=$(curl -s "https://${HOST_API}${PATH_API}" | grep "browser_download_url" | grep -E "linux-x86-64|ubuntu-x86-64" | head -n 1 | cut -d '"' -f 4) \
    && wget -q "$URL" -O /tmp/sf_archive \
    && mkdir -p /tmp/sf_extracted \
    && tar -xf /tmp/sf_archive -C /tmp/sf_extracted \
    && SF_BIN=$(find /tmp/sf_extracted -type f -name "stockfish*" ! -name "*.tar*" ! -name "*.gz" | head -n 1) \
    && mv "$SF_BIN" /usr/local/bin/stockfish \
    && chmod +x /usr/local/bin/stockfish \
    && rm -rf /tmp/sf_archive /tmp/sf_extracted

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

EXPOSE 10000

CMD ["gunicorn", "-b", "0.0.0.0:10000", "--workers", "1", "--threads", "4", "--timeout", "120", "stockfish_server:app"]
