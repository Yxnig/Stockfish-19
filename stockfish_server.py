"""
Small HTTP server around a local Stockfish binary (use the Stockfish 19 build).

  pip install flask
  STOCKFISH_PATH=C:\\stockfish\\stockfish-windows-x86-64-avx2.exe python stockfish_server.py

Settings (environment variables):
  STOCKFISH_PATH  path to the engine binary          (default: "stockfish")
  HOST            address to listen on               (default: 127.0.0.1 = this PC only)
  PORT            port                               (default: 5000)
  TOKEN           optional password; clients must send it in the X-Token header
  THREADS, HASH   engine threads / hash size in MB   (default: ALL cores / 40% of your RAM, max 8 GB)
  MAX_DEPTH       highest depth a client may ask for (default: 99)
  MAX_MS          hard time cap per request in ms    (default: 120000)
  SYZYGY_PATH     optional folder with Syzygy endgame tablebase files (.rtbw / .rtbz).
                  With them the engine plays every endgame of up to 5-7 pieces perfectly.

Only set HOST=0.0.0.0 if you need another device (like a phone) to reach it, and
then also set a TOKEN.

POST /analyse   {"fen": "...", "depth": 18, "movetime": 2000, "searchmoves": "e2e4 d2d4"}
  ->            {"bestmove": "e2e4", "eval": 0.31, "mate": null, "depth": 18, "stalemate_avoided": false}
  eval is in pawns from White's point of view; mate is moves to mate (negative = against White).

Stalemate guard: if you are clearly winning and the engine's move would stalemate the
opponent, that move is thrown out and the next best one is searched instead.
"""
import os
import re
import subprocess
import threading

from flask import Flask, jsonify, request

ENGINE_PATH = os.environ.get("STOCKFISH_PATH", "stockfish")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5000"))
TOKEN = os.environ.get("TOKEN", "")


def default_hash_mb():
    """Hash table size: 40% of your RAM (between 256 MB and 8 GB). More hash = stronger play."""
    try:
        if os.name == "nt":
            import ctypes

            class MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = MemStatus()
            st.dwLength = ctypes.sizeof(MemStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            total_mb = st.ullTotalPhys // (1024 * 1024)
        else:
            with open("/proc/meminfo") as f:
                total_mb = int(f.readline().split()[1]) // 1024
        return max(256, min(8192, int(total_mb * 0.4)))
    except Exception:
        return 1024


# full power by default: every core and a big hash table
THREADS = int(os.environ.get("THREADS", str(max(1, os.cpu_count() or 1))))
HASH_MB = int(os.environ.get("HASH", str(default_hash_mb())))
MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "99"))
MAX_MS = int(os.environ.get("MAX_MS", "120000"))
SYZYGY_PATH = os.environ.get("SYZYGY_PATH", "")

# a win is "clear" from this many centipawns on (stalemate guard only matters then)
CLEAR_WIN_CP = 150

# 4-6 field FEN, only legal characters (no line breaks, so nothing can be injected)
FEN_RE = re.compile(
    r"^[pnbrqkPNBRQK1-8/]{15,90} [wb] (?:-|[KQkq]{1,4}) (?:-|[a-h][36])(?: \d{1,3} \d{1,4})?\Z"
)
MOVE_RE = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")
PERFT_RE = re.compile(r"^([a-h][1-8][a-h][1-8][qrbn]?):\s*\d+\s*$")

app = Flask(__name__)


class Engine:
    """One long-running Stockfish process, used by one request at a time."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None

    # ---------- low level ----------
    def _send(self, text):
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def _readline(self):
        line = self.proc.stdout.readline()
        if line == "":
            raise RuntimeError("engine closed")
        return line.strip()

    def _wait_for(self, token):
        while self._readline() != token:
            pass

    def _start(self):
        self.proc = subprocess.Popen(
            [ENGINE_PATH],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._send("uci")
        self._wait_for("uciok")
        self._send(f"setoption name Threads value {THREADS}")
        self._send(f"setoption name Hash value {HASH_MB}")
        self._send("setoption name Move Overhead value 30")
        if SYZYGY_PATH:
            self._send(f"setoption name SyzygyPath value {SYZYGY_PATH}")
        self._send("isready")
        self._wait_for("readyok")

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    # ---------- helpers (call only while holding the lock) ----------
    def _search(self, fen, depth, movetime, searchmoves=None):
        """Returns (bestmove, cp, mate, reached_depth) from the side to move's point of view."""
        self._send(f"position fen {fen}")
        go = f"go depth {depth} movetime {movetime}"
        if searchmoves:
            go += " searchmoves " + " ".join(searchmoves)  # must be last
        self._send(go)

        cp = None
        mate = None
        reached = 0
        best = None
        while True:
            line = self._readline()
            if line.startswith("info") and " score " in line and " pv " in line:
                m = re.search(r"\bdepth (\d+)", line)
                if m:
                    reached = int(m.group(1))
                m = re.search(r"\bscore cp (-?\d+)", line)
                if m:
                    cp, mate = int(m.group(1)), None
                m = re.search(r"\bscore mate (-?\d+)", line)
                if m:
                    mate, cp = int(m.group(1)), None
            elif line.startswith("bestmove"):
                parts = line.split()
                best = parts[1] if len(parts) > 1 else None
                break
        return best, cp, mate, reached

    def _legal_moves(self, fen):
        """All legal moves, using Stockfish's own move generator (go perft 1)."""
        self._send(f"position fen {fen}")
        self._send("go perft 1")
        moves = []
        while True:
            line = self._readline()
            m = PERFT_RE.match(line)
            if m:
                moves.append(m.group(1))
            elif line.startswith("Nodes searched"):
                break
        return moves

    def _result_after(self, fen, move):
        """'checkmate', 'stalemate' or None for the position after playing `move`."""
        self._send(f"position fen {fen} moves {move}")
        self._send("go depth 1")
        mate0 = False
        no_move = False
        while True:
            line = self._readline()
            if line.startswith("info") and "score mate 0" in line:
                mate0 = True
            elif line.startswith("bestmove"):
                parts = line.split()
                no_move = len(parts) > 1 and parts[1] == "(none)"
                break
        if no_move:
            return "checkmate" if mate0 else "stalemate"
        return None

    # ---------- public ----------
    def analyse(self, fen, depth, movetime, searchmoves=None):
        with self.lock:
            if not self._alive():
                self._start()
            try:
                # no "ucinewgame": the engine keeps its hash table between moves
                best, cp, mate, reached = self._search(fen, depth, movetime, searchmoves)

                # --- stalemate guard ---
                avoided = False
                clearly_winning = (mate is not None and mate > 0) or (cp is not None and cp >= CLEAR_WIN_CP)
                if best and clearly_winning and not (mate is not None and mate > 0):
                    banned = set()
                    for _ in range(4):
                        if self._result_after(fen, best) != "stalemate":
                            break
                        avoided = True
                        banned.add(best)
                        pool = searchmoves or self._legal_moves(fen)
                        others = [m for m in pool if m not in banned]
                        if not others:
                            break
                        best2, cp2, mate2, reached2 = self._search(fen, depth, max(300, movetime // 2), others)
                        if not best2 or best2 == "(none)":
                            break
                        best, cp, mate, reached = best2, cp2, mate2, reached2
            except Exception:
                # restart next time if anything went wrong
                try:
                    self.proc.kill()
                except Exception:
                    pass
                self.proc = None
                raise

        # Stockfish reports from the side to move: convert to White's point of view
        white_to_move = fen.split(" ")[1] == "w"
        sign = 1 if white_to_move else -1
        return {
            "bestmove": best if best and MOVE_RE.match(best) else None,
            "eval": None if cp is None else round(sign * cp / 100.0, 2),
            "mate": None if mate is None else sign * mate,
            "depth": reached,
            "stalemate_avoided": avoided,
        }


engine = Engine()


@app.route("/analyse", methods=["POST"])
def analyse_endpoint():
    if TOKEN and request.headers.get("X-Token") != TOKEN:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    fen = data.get("fen")
    if not isinstance(fen, str) or not FEN_RE.match(fen.strip()):
        return jsonify({"error": "invalid fen"}), 400

    try:
        depth = int(data.get("depth", 15))
    except (TypeError, ValueError):
        depth = 15
    depth = max(1, min(depth, MAX_DEPTH))

    try:
        movetime = int(data.get("movetime", MAX_MS))
    except (TypeError, ValueError):
        movetime = MAX_MS
    movetime = max(100, min(movetime, MAX_MS))  # engine thinks at most this long

    # optional: only consider these moves (space separated UCI), used for anti-repetition
    searchmoves = None
    raw = data.get("searchmoves")
    if isinstance(raw, str) and raw.strip():
        parts = raw.split()
        if len(parts) > 256 or not all(MOVE_RE.match(p) for p in parts):
            return jsonify({"error": "invalid searchmoves"}), 400
        searchmoves = parts

    try:
        result = engine.analyse(fen.strip(), depth, movetime, searchmoves)
    except Exception:
        return jsonify({"error": "engine error"}), 500
    if not result["bestmove"]:
        return jsonify({"error": "no legal move"}), 422
    return jsonify(result)


@app.route("/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    print(f"Stockfish server on http://{HOST}:{PORT}  (engine: {ENGINE_PATH})")
    print(f"threads: {THREADS}, hash: {HASH_MB} MB, max depth: {MAX_DEPTH}, max time: {MAX_MS} ms")
    if SYZYGY_PATH:
        print(f"Syzygy tablebases: {SYZYGY_PATH}")
    if HOST != "127.0.0.1" and not TOKEN:
        print("WARNING: listening on the network without a TOKEN. Anyone who can reach this port can use your CPU.")
    app.run(host=HOST, port=PORT, threaded=True)
