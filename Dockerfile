# Stockfish 19 + the HTTP server, for Render (Docker web service)
FROM python:3.12-slim

# official Stockfish 19 build for Linux (universal: picks the best code for the CPU it runs on)
ADD https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz /tmp/stockfish.tar.gz
RUN tar -xzf /tmp/stockfish.tar.gz -C /tmp \
 && cp /tmp/stockfish/stockfish-linux-x86-64-universal /usr/local/bin/stockfish \
 && chmod +x /usr/local/bin/stockfish \
 && rm -rf /tmp/stockfish /tmp/stockfish.tar.gz

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY stockfish_server.py .

ENV STOCKFISH_PATH=/usr/local/bin/stockfish
# small defaults that fit Render's free/starter plans; raise them on a bigger plan
ENV THREADS=1
ENV HASH=128

# Render gives the port in $PORT. One worker (one engine), several request threads.
CMD gunicorn --bind 0.0.0.0:${PORT:-10000} --workers 1 --threads 4 --timeout 300 stockfish_server:app
