"""
Small HTTP server around a local Stockfish binary (use the Stockfish 19 build).

  pip install flask
  STOCKFISH_PATH=C:\\stockfish\\stockfish-windows-x86-64-avx2.exe python stockfish_server.py

Settings (environment variables):
  STOCKFISH_PATH  path to the engine binary          (default: "stockfish")
  HOST            address to listen on               (default: 127.0.0.1 = this PC only)
  PORT            port                               (default: 5000)
  TOKEN           optional password; clients must send it in the X-Token header
  THREADS, HASH   engine threads / hash size in MB   (container-aware defaults; max 8 threads / 4 GB hash)
  MAX_DEPTH       highest depth a client may ask for (default: 99)
  MAX_MS          hard time cap per request in ms    (default: 120000)
  SYZYGY_PATH     optional folder with Syzygy endgame tablebase files (.rtbw / .rtbz).
                  With them the engine plays every endgame of up to 5-7 pieces perfectly.

Only set HOST=0.0.0.0 if you need another device (like a phone) to reach it, and
then also set a TOKEN.

POST /analyse   {"fen": "...", "depth": 30, "movetime": 2000, "searchmoves": "e2e4 d2d4",
                 "moves": "e2e4 e7e5 ...", "brilliant": true}
  ->            {"bestmove": "e2e4", "eval": 0.31, "mate": null, "depth": 30,
                 "stalemate_avoided": false, "stalemate_played": false, "sacrifice": false, "history_used": true}
  eval is in pawns from White's point of view; mate is moves to mate (negative = against White).

moves        the game so far (UCI, from the standard start position). With it, Stockfish knows about
             repetitions and the 50-move rule: it avoids a draw by repetition when it is winning and
             takes one when it is worse. That is the accurate way to do "anti-repetition".
brilliant    among moves that are (almost) as good as the best one, prefer a sound piece sacrifice.
extend       if the search is still unstable near the end, reserve time for a deeper follow-up search.
ponder       (default on, env PONDER=0 turns it off) after answering, keep searching the position after
             our move and the reply we expect. When the opponent plays it, the next search starts from a
             warm hash table: effectively more thinking time, the biggest gain against another engine.
stalemate    "auto stalemate": when you are LOSING (evaluation -1.5 or worse, or the opponent is clearly
             ahead in material) and a legal move stalemates the opponent, play it - a guaranteed draw.
             (When you are winning, the opposite is guaranteed: a stalemating move is never played.)

Stalemate guard: if you are clearly winning and the engine's move would stalemate the
opponent, that move is thrown out and the next best one is searched instead.
"""
import os
import queue
import re
import subprocess
import threading

from flask import Flask, jsonify, request

ENGINE_PATH = os.environ.get("STOCKFISH_PATH", "stockfish")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5000"))
TOKEN = os.environ.get("TOKEN", "")


def _available_memory_mb():
    """Return the best available estimate of this process/container memory limit."""
    limits = []
    try:
        with open("/sys/fs/cgroup/memory.max", "r") as f:
            raw = f.read().strip()
        if raw != "max":
            value = int(raw)
            if value > 0:
                limits.append(value // (1024 * 1024))
    except Exception:
        pass
    try:
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes", "r") as f:
            value = int(f.read().strip())
        if 0 < value < (1 << 60):
            limits.append(value // (1024 * 1024))
    except Exception:
        pass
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
            limits.append(st.ullTotalPhys // (1024 * 1024))
        else:
            with open("/proc/meminfo") as f:
                limits.append(int(f.readline().split()[1]) // 1024)
    except Exception:
        pass
    return min(limits) if limits else 1024


def default_hash_mb():
    """Use a safe fraction of actual container RAM for Stockfish's transposition table."""
    try:
        total_mb = _available_memory_mb()
        return max(64, min(4096, int(total_mb * 0.30)))
    except Exception:
        return 256

# Resource-aware defaults: avoid over-allocating CPU or host RAM in a container.
# Conservative container-aware defaults. Override these only after checking
# the CPU and RAM limits available to this server.
THREADS = max(
    1,
    min(4, int(os.environ.get("THREADS", str(max(1, os.cpu_count() or 1)))))
)
HASH_MB = int(os.environ.get("HASH", str(default_hash_mb())))
MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "99"))
MAX_MS = int(os.environ.get("MAX_MS", "120000"))
DEFAULT_DEPTH = int(os.environ.get("DEFAULT_DEPTH", "99"))
DEFAULT_MOVETIME = int(os.environ.get("DEFAULT_MOVETIME", "20000"))
# Fast-response profile for bullet games. The client can request it with {"bullet": true}.
BULLET_MOVETIME = max(100, int(os.environ.get("BULLET_MOVETIME", "500")))
BULLET_MAX_DEPTH = max(6, int(os.environ.get("BULLET_MAX_DEPTH", "14")))
SYZYGY_PATH = os.environ.get("SYZYGY_PATH", "")
# pondering: keep thinking about the expected reply while the opponent is on move
PONDER_DEFAULT = os.environ.get("PONDER", "1") != "0"

# a win is "clear" from this many centipawns on (stalemate guard only matters then)
CLEAR_WIN_CP = 150
# "losing" for the auto-stalemate rescue (centipawns, from the side to move)
LOSING_CP = -150

# 4-6 field FEN, only legal characters (no line breaks, so nothing can be injected)
FEN_RE = re.compile(
    r"^[pnbrqkPNBRQK1-8/]{15,90} [wb] (?:-|[KQkq]{1,4}) (?:-|[a-h][36])(?: \d{1,3} \d{1,4})?\Z"
)
MOVE_RE = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")
PIECE_VALUES = {"p": 1, "n": 3, "b": 3, "r": 5, "q": 9}
BRILLIANT_WINDOW_CP = int(os.environ.get("BRILLIANT_WINDOW", "12"))   # max eval loss vs the best move
BRILLIANT_MULTIPV = int(os.environ.get("BRILLIANT_MULTIPV", "5"))     # how many candidate moves to compare
BRILLIANT_MIN_SAC = 2          # pawns of material given up (a minor piece is 3)
BRILLIANT_MAX_CP = 900         # not when you are already crushing
BRILLIANT_MIN_CP = -150        # not when you are already lost


def material_diff(fen, me_white):
    """Material (pawn units) of 'me' minus the opponent, read from a FEN."""
    w = b = 0
    for ch in fen.split(" ")[0]:
        v = PIECE_VALUES.get(ch.lower())
        if v:
            if ch.isupper():
                w += v
            else:
                b += v
    return (w - b) if me_white else (b - w)


def fen_key(fen):
    return " ".join(fen.split(" ")[:3])


def line_score(line):
    """Centipawn-like score of a PV line (mates become very large numbers)."""
    if line.get("mate") is not None:
        m = line["mate"]
        return (100000 - abs(m) * 10) * (1 if m > 0 else -1)
    return line.get("cp") if line.get("cp") is not None else 0

PERFT_RE = re.compile(r"^([a-h][1-8][a-h][1-8][qrbn]?):\s*\d+\s*$")

# On Render the server is on the public internet: never run it without a password
if os.environ.get("RENDER") and not TOKEN:
    raise SystemExit(
        "Set a TOKEN environment variable in the Render dashboard (Environment tab). "
        "Without it anyone on the internet could use your server."
    )

app = Flask(__name__)


class Engine:
    """One long-running Stockfish process, used by one request at a time."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.q = None
        self.pondering = False

    # ---------- low level ----------
    def _send(self, text):
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def _readline(self, timeout=None):
        try:
            line = self.q.get(timeout=timeout or (MAX_MS / 1000.0 + 60))
        except queue.Empty:
            raise RuntimeError("engine timeout")
        if line is None:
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
        # a reader thread drains the engine output all the time: while it ponders it prints a lot
        self.q = queue.Queue()
        self.pondering = False

        def pump(proc, q):
            try:
                for line in proc.stdout:
                    q.put(line.rstrip("\r\n"))
            except Exception:
                pass
            q.put(None)

        threading.Thread(target=pump, args=(self.proc, self.q), daemon=True).start()
        self._send("uci")
        self._wait_for("uciok")
        self._send(f"setoption name Threads value {THREADS}")
        self._send(f"setoption name Hash value {HASH_MB}")
        # Explicitly disable Stockfish strength limiting and use its maximum skill setting.
        self._send("setoption name Skill Level value 20")
        self._send("setoption name UCI_LimitStrength value false")
        self._send("setoption name Move Overhead value 30")
        if SYZYGY_PATH:
            self._send(f"setoption name SyzygyPath value {SYZYGY_PATH}")
        self._send("isready")
        self._wait_for("readyok")

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _stop_pondering(self):
        """Stops the background search (its hash-table work stays, which is the whole point)."""
        if not self.pondering:
            return
        self.pondering = False
        self._send("stop")
        while not self._readline(timeout=15).startswith("bestmove"):
            pass

    def _start_pondering(self, poscmd, best, reply):
        """Think about the position after our move and the opponent's expected reply."""
        self._send("setoption name MultiPV value 1")
        self._send(self._pos_plus(poscmd, [best, reply]))
        self._send("go infinite")
        self.pondering = True

    def _restart(self):
        try:
            if self.proc:
                self.proc.kill()
        except Exception:
            pass
        self.proc = None
        self._start()

    # ---------- helpers (call only while holding the lock) ----------
    @staticmethod
    def _pos_plus(poscmd, mv_list):
        """The position command with extra moves appended."""
        extra = " ".join(mv_list)
        if " moves " in poscmd or poscmd.endswith(" moves"):
            return poscmd + " " + extra
        return poscmd + " moves " + extra

    def _fen_of(self, poscmd):
        """FEN of a position, using Stockfish's own 'd' command."""
        self._send(poscmd)
        self._send("d")
        self._send("isready")
        fen = None
        while True:
            line = self._readline()
            if line.startswith("Fen:"):
                fen = line[4:].strip()
            elif line == "readyok":
                break
        return fen

    def _resolve_position(self, fen, moves):
        """Use the game's move history when it really leads to this FEN, otherwise the plain FEN."""
        if moves:
            cmd = "position startpos moves " + " ".join(moves)
            try:
                got = self._fen_of(cmd)
            except RuntimeError:
                # Stockfish 19 exits when a move in the history is illegal (for example in a game
                # mode that does not start from the normal position): restart it, use the plain FEN
                self._restart()
                got = None
            if got and fen_key(got) == fen_key(fen):
                return cmd, True
        return f"position fen {fen}", False

    def _search(self, poscmd, depth, movetime, searchmoves=None, multipv=1):
        """Returns dict(best, cp, mate, depth, lines) - scores are from the side to move's point of view."""
        self._send(f"setoption name MultiPV value {multipv}")
        self._send(poscmd)
        go = f"go depth {depth} movetime {movetime}"
        if searchmoves:
            go += " searchmoves " + " ".join(searchmoves)  # must be last
        self._send(go)

        lines = {}
        trace = []
        reached = 0
        best = None
        while True:
            line = self._readline()
            if line.startswith("info") and " score " in line and " pv " in line:
                mi = re.search(r"\bmultipv (\d+)", line)
                idx = int(mi.group(1)) if mi else 1
                entry = {"cp": None, "mate": None, "pv": []}
                m = re.search(r"\bdepth (\d+)", line)
                if m:
                    entry["depth"] = int(m.group(1))
                    if idx == 1:
                        reached = entry["depth"]
                m = re.search(r"\bscore cp (-?\d+)", line)
                if m:
                    entry["cp"] = int(m.group(1))
                m = re.search(r"\bscore mate (-?\d+)", line)
                if m:
                    entry["mate"] = int(m.group(1))
                entry["pv"] = line.split(" pv ", 1)[1].split()
                lines[idx] = entry
                if idx == 1 and entry["pv"] and "depth" in entry:
                    trace.append((entry["depth"], entry["pv"][0], line_score(entry)))
            elif line.startswith("bestmove"):
                parts = line.split()
                best = parts[1] if len(parts) > 1 else None
                break
        first = lines.get(1, {})
        return {"best": best, "cp": first.get("cp"), "mate": first.get("mate"), "depth": reached, "lines": lines, "trace": trace}

    def _legal_moves(self, poscmd):
        """All legal moves, using Stockfish's own move generator (go perft 1)."""
        self._send(poscmd)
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

    def _result_after(self, poscmd, move):
        """'checkmate', 'stalemate' or None for the position after playing `move`."""
        self._send(self._pos_plus(poscmd, [move]))
        self._send("go depth 2")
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

    @staticmethod
    def _unstable(trace):
        """True when the last iterations still changed their mind: worth a little more time."""
        by_depth = {}
        for depth, move, score in trace:
            by_depth[depth] = (move, score)
        depths = sorted(by_depth)
        if len(depths) < 4 or depths[-1] < 10:
            return False
        last = depths[-5:]
        moves = [by_depth[d][0] for d in last]
        scores = [by_depth[d][1] for d in last]
        if len(set(moves[-3:])) > 1:
            return True                      # best move still changing near the end
        finite = [x for x in scores if abs(x) < 100000]
        if len(finite) >= 3 and max(finite) - min(finite) >= 55:
            return True                      # evaluation is swinging in a tactical position
        if abs(scores[-1]) < 100000 and max(scores[:-1]) - scores[-1] >= 30:
            return True                      # the evaluation just dropped
        return False

    def _pick_brilliant(self, fen, poscmd, res, window):
        """Among moves that are almost as good as the best, prefer a sound material sacrifice."""
        lines = res["lines"]
        if 1 not in lines:
            return None
        best_score = line_score(lines[1])
        if best_score > BRILLIANT_MAX_CP or best_score < BRILLIANT_MIN_CP:
            return None
        me_white = fen.split(" ")[1] == "w"
        base = material_diff(fen, me_white)
        found = []
        for idx in sorted(lines):
            l = lines[idx]
            pv = [m for m in l["pv"] if MOVE_RE.match(m)]
            if not pv or l.get("mate") is not None:
                continue
            sc = line_score(l)
            if sc < best_score - window:
                continue
            plies = min(len(pv), 6)
            if plies % 2:
                plies -= 1          # end after the opponent's reply, so recaptures are counted
            if plies < 2:
                continue
            after = self._fen_of(self._pos_plus(poscmd, pv[:plies]))
            if not after:
                continue
            sac = base - material_diff(after, me_white)
            if sac >= BRILLIANT_MIN_SAC:
                found.append((sc, sac, pv[0], l))
        if not found:
            return None
        found.sort(key=lambda f: (f[0], f[1]), reverse=True)
        sc, sac, move, l = found[0]
        return move, l

    # ---------- public ----------
    def analyse(self, fen, depth, movetime, searchmoves=None, moves=None, brilliant=False, window=None, stalemate_mode=False, extend=False, ponder=None, max_accuracy=False, bullet_mode=False):
        window = BRILLIANT_WINDOW_CP if window is None else window
        with self.lock:
            if not self._alive():
                self._start()
            try:
                self._stop_pondering()   # the opponent has moved: end the background search
                ponder = PONDER_DEFAULT if ponder is None else ponder

                # Bullet prioritizes response latency: one short MultiPV-1 search, no
                # follow-up deepening, ponder-stop wait, or expensive stalemate scans.
                # Repetition awareness remains enabled through the supplied move history.
                if bullet_mode:
                    depth = min(depth, BULLET_MAX_DEPTH)
                    movetime = min(movetime, BULLET_MOVETIME)
                    brilliant = False
                    extend = False
                    ponder = False
                    stalemate_mode = False

                # use the game history when it matches (repetition + 50-move rule awareness)
                poscmd, history_used = self._resolve_position(fen, moves)

                # Max Accuracy is strict: one principal variation, no sacrifice preference.
                if max_accuracy:
                    brilliant = False
                mpv = BRILLIANT_MULTIPV if brilliant else 1

                # Reserve part of the request budget for a deeper follow-up search.
                # Repeating the same depth would not help when the first search already
                # reached its depth limit, so the second pass raises the depth ceiling.
                first_time = max(100, int(movetime * 0.65)) if extend else movetime
                res = self._search(poscmd, depth, first_time, searchmoves, mpv)
                best, cp, mate, reached = res["best"], res["cp"], res["mate"], res["depth"]

                extended = False
                remaining_time = max(0, movetime - first_time)
                if (
                    extend
                    and remaining_time >= 300
                    and best
                    and best != "(none)"
                ):
                    # Always spend the reserved part of the time budget. If the
                    # principal variation is unstable, search more aggressively;
                    # otherwise still deepen the same position using the warm hash.
                    unstable = self._unstable(res["trace"])
                    deeper_depth = min(MAX_DEPTH, depth + (12 if unstable else 6))
                    r2 = self._search(poscmd, deeper_depth, remaining_time, searchmoves, mpv)
                    if r2["best"] and r2["best"] != "(none)":
                        res = r2
                        best, cp, mate, reached = r2["best"], r2["cp"], r2["mate"], r2["depth"]
                        extended = True

                # --- forced-mate priority ---
                # A positive mate score means the side to move has a forced win.
                # Never allow optional sacrifice/brilliant selection to replace that line.
                mate_priority = mate is not None and mate > 0
                sacrifice = False
                if brilliant and best and not mate_priority:
                    pick = self._pick_brilliant(fen, poscmd, res, window)
                    if pick:
                        move, l = pick
                        sacrifice = True
                        best, cp, mate = move, l.get("cp"), l.get("mate")

                # --- auto stalemate: when losing, take an immediate stalemate (= a draw) if there is one ---
                stalemate_played = False
                if stalemate_mode and best:
                    me_white_now = fen.split(" ")[1] == "w"
                    mat = material_diff(fen, me_white_now)
                    losing = (
                        (cp is not None and cp <= LOSING_CP)
                        or (mate is not None and mate < 0)
                        or (mat <= -3 and (cp is None or cp <= -80))
                    )
                    if losing:
                        for cand in (searchmoves or self._legal_moves(poscmd)):
                            if self._result_after(poscmd, cand) == "stalemate":
                                best, cp, mate = cand, 0, None
                                stalemate_played = True
                                sacrifice = False
                                break

                # --- stalemate guard ---
                avoided = False
                clearly_winning = (mate is not None and mate > 0) or (cp is not None and cp >= CLEAR_WIN_CP)
                if best and clearly_winning and not (mate is not None and mate > 0):
                    banned = set()
                    for _ in range(4):
                        if self._result_after(poscmd, best) != "stalemate":
                            break
                        avoided = True
                        sacrifice = False
                        banned.add(best)
                        pool = searchmoves or self._legal_moves(poscmd)
                        others = [m for m in pool if m not in banned]
                        if not others:
                            break
                        r2 = self._search(poscmd, depth, max(300, movetime // 2), others, 1)
                        if not r2["best"] or r2["best"] == "(none)":
                            break
                        best, cp, mate, reached = r2["best"], r2["cp"], r2["mate"], r2["depth"]

                # --- pondering: think on the opponent's time about the move we expect them to play ---
                if ponder and best and not sacrifice and not avoided and not stalemate_played:
                    pv = (res["lines"].get(1) or {}).get("pv") or []
                    if len(pv) >= 2 and pv[0] == best and MOVE_RE.match(pv[1]):
                        self._start_pondering(poscmd, best, pv[1])
            except Exception:
                # restart next time if anything went wrong
                self.pondering = False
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
            "stalemate_played": stalemate_played,
            "sacrifice": sacrifice,
            "history_used": history_used,
            "extended": extended,
            "pondering": self.pondering,
            "mate_priority": bool(mate is not None and mate > 0),
            "principal_variation": ((res.get("lines", {}).get(1) or {}).get("pv") or []),
            "bullet_mode": bool(bullet_mode),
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

    # Accept both the simple boolean and common client naming variants.
    bullet_mode = (data.get("bullet") is True or data.get("bullet_mode") is True
                   or str(data.get("mode", "")).strip().lower() == "bullet")

    try:
        depth = int(data.get("depth", DEFAULT_DEPTH))
    except (TypeError, ValueError):
        depth = DEFAULT_DEPTH
    depth = max(1, min(depth, MAX_DEPTH))

    try:
        movetime = int(data.get("movetime", DEFAULT_MOVETIME))
    except (TypeError, ValueError):
        movetime = DEFAULT_MOVETIME
    movetime = max(100, min(movetime, MAX_MS))  # engine thinks at most this long
    if bullet_mode:
        depth = min(depth, BULLET_MAX_DEPTH)
        movetime = min(movetime, BULLET_MOVETIME)

    # optional: only consider these moves (space separated UCI), used for anti-repetition
    searchmoves = None
    raw = data.get("searchmoves")
    if isinstance(raw, str) and raw.strip():
        parts = raw.split()
        if len(parts) > 256 or not all(MOVE_RE.match(p) for p in parts):
            return jsonify({"error": "invalid searchmoves"}), 400
        searchmoves = parts

    # optional: the game so far (UCI moves from the start position)
    moves = None
    raw_moves = data.get("moves")
    if isinstance(raw_moves, str) and raw_moves.strip():
        parts = raw_moves.split()
        if len(parts) <= 800 and all(MOVE_RE.match(p) for p in parts):
            moves = parts
        else:
            return jsonify({"error": "invalid moves"}), 400

    # Accept actual JSON booleans only; strings such as "false" must not become True.
    max_accuracy = data.get("max_accuracy") is True
    brilliant = data.get("brilliant") is True and not max_accuracy
    stalemate_mode = data.get("stalemate") is True
    extend = data.get("extend", True) is True and not bullet_mode
    ponder = data.get("ponder")
    ponder = None if ponder is None else (ponder is True)
    if bullet_mode:
        brilliant = False
        stalemate_mode = False
        ponder = False

    try:
        result = engine.analyse(fen.strip(), depth, movetime, searchmoves, moves, brilliant, None, stalemate_mode, extend, ponder, max_accuracy, bullet_mode)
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
    print(f"default search: depth {DEFAULT_DEPTH}, {DEFAULT_MOVETIME} ms; full-budget adaptive deepening enabled by default")
    print(f"bullet profile: {BULLET_MOVETIME} ms, max depth {BULLET_MAX_DEPTH}; request with bullet=true")
    print("search mode: MultiPV 1 unless brilliant mode is explicitly requested; full-strength settings")
    print("strength limiting: disabled; Skill Level: 20; forced-mate priority: enabled")
    if SYZYGY_PATH:
        print(f"Syzygy tablebases: {SYZYGY_PATH}")
    if HOST != "127.0.0.1" and not TOKEN:
        print("WARNING: listening on the network without a TOKEN. Anyone who can reach this port can use your CPU.")
    app.run(host=HOST, port=PORT, threaded=True)
