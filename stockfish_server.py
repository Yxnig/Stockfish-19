"""
Stockfish 19 HTTP analysis server.

Install:
    pip install flask

Run:
    STOCKFISH_PATH=C:\\stockfish\\stockfish.exe python stockfish_server.py

Environment:
    STOCKFISH_PATH, HOST, PORT, TOKEN
    THREADS, HASH, MAX_DEPTH, MAX_MS
    DEFAULT_DEPTH, DEFAULT_MOVETIME
    SYZYGY_PATH, PONDER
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
            st.dwLength = ctypes.sizeof(st)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            limits.append(st.ullTotalPhys // (1024 * 1024))
        else:
            with open("/proc/meminfo") as f:
                limits.append(int(f.readline().split()[1]) // 1024)
    except Exception:
        pass

    return min(limits) if limits else 1024


def default_hash_mb():
    try:
        total_mb = _available_memory_mb()
        return max(64, min(4096, int(total_mb * 0.30)))
    except Exception:
        return 256


THREADS = max(
    1,
    min(4, int(os.environ.get(
        "THREADS",
        str(max(1, os.cpu_count() or 1))
    )))
)

HASH_MB = int(os.environ.get("HASH", str(default_hash_mb())))
MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "99"))
MAX_MS = int(os.environ.get("MAX_MS", "120000"))
DEFAULT_DEPTH = int(os.environ.get("DEFAULT_DEPTH", "99"))
DEFAULT_MOVETIME = int(os.environ.get("DEFAULT_MOVETIME", "20000"))
SYZYGY_PATH = os.environ.get("SYZYGY_PATH", "")
PONDER_DEFAULT = os.environ.get("PONDER", "1") != "0"

CLEAR_WIN_CP = 150
LOSING_CP = -150

FEN_RE = re.compile(
    r"^[pnbrqkPNBRQK1-8/]{15,90} [wb] "
    r"(?:-|[KQkq]{1,4}) "
    r"(?:-|[a-h][36])"
    r"(?: \d{1,3} \d{1,4})?\Z"
)

MOVE_RE = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")

PIECE_VALUES = {
    "p": 1,
    "n": 3,
    "b": 3,
    "r": 5,
    "q": 9,
}

BRILLIANT_WINDOW_CP = int(os.environ.get("BRILLIANT_WINDOW", "12"))
BRILLIANT_MULTIPV = int(os.environ.get("BRILLIANT_MULTIPV", "5"))
BRILLIANT_MIN_SAC = 2
BRILLIANT_MAX_CP = 900
BRILLIANT_MIN_CP = -150

PERFT_RE = re.compile(r"^([a-h][1-8][a-h][1-8][qrbn]?):\s*\d+\s*$")


if os.environ.get("RENDER") and not TOKEN:
    raise SystemExit(
        "Set a TOKEN environment variable in the Render dashboard. "
        "Without it anyone on the internet could use your server."
    )


app = Flask(__name__)


def material_diff(fen, me_white):
    w = b = 0

    for ch in fen.split(" ")[0]:
        value = PIECE_VALUES.get(ch.lower())

        if value:
            if ch.isupper():
                w += value
            else:
                b += value

    return (w - b) if me_white else (b - w)


def fen_key(fen):
    return " ".join(fen.split()[:4])


def fen_matches(got, requested):
    """
    Verify all FEN fields supplied by the client.
    This includes the halfmove and fullmove counters when supplied.
    """
    got_fields = got.split()
    requested_fields = requested.split()

    return (
        len(got_fields) >= len(requested_fields)
        and got_fields[:len(requested_fields)] == requested_fields
    )


def line_score(line):
    if line.get("mate") is not None:
        mate = line["mate"]
        return (100000 - abs(mate) * 10) * (
            1 if mate > 0 else -1
        )

    return line.get("cp") if line.get("cp") is not None else 0


class Engine:
    """One long-running Stockfish process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.q = None
        self.pondering = False

    # --------------------------------------------------
    # LOW LEVEL ENGINE COMMUNICATION
    # --------------------------------------------------

    def _send(self, text):
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def _readline(self, timeout=None):
        try:
            line = self.q.get(
                timeout=timeout or (MAX_MS / 1000.0 + 60)
            )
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

        self.q = queue.Queue()
        self.pondering = False

        def pump(proc, q):
            try:
                for line in proc.stdout:
                    q.put(line.rstrip("\r\n"))
            except Exception:
                pass

            q.put(None)

        threading.Thread(
            target=pump,
            args=(self.proc, self.q),
            daemon=True,
        ).start()

        self._send("uci")
        self._wait_for("uciok")

        self._send(f"setoption name Threads value {THREADS}")
        self._send(f"setoption name Hash value {HASH_MB}")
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
        if not self.pondering:
            return

        self.pondering = False
        self._send("stop")

        while not self._readline(timeout=15).startswith("bestmove"):
            pass

    def _start_pondering(self, poscmd, best, reply):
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

    # --------------------------------------------------
    # POSITION HELPERS
    # --------------------------------------------------

    @staticmethod
    def _pos_plus(poscmd, mv_list):
        extra = " ".join(mv_list)

        if " moves " in poscmd or poscmd.endswith(" moves"):
            return poscmd + " " + extra

        return poscmd + " moves " + extra

    def _fen_of(self, poscmd):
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
        """
        Trust game history only if it produces the supplied FEN.
        Otherwise, use the supplied FEN directly.
        """
        if moves:
            cmd = "position startpos moves " + " ".join(moves)

            try:
                got = self._fen_of(cmd)
            except RuntimeError:
                self._restart()
                got = None

            if got and fen_matches(got, fen):
                return cmd, True

        return f"position fen {fen}", False

    # --------------------------------------------------
    # SEARCH
    # --------------------------------------------------

    def _search(
        self,
        poscmd,
        depth,
        movetime,
        searchmoves=None,
        multipv=1,
    ):
        self._send(f"setoption name MultiPV value {multipv}")
        self._send(poscmd)

        go = f"go depth {depth} movetime {movetime}"

        if searchmoves:
            go += " searchmoves " + " ".join(searchmoves)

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

                entry = {
                    "cp": None,
                    "mate": None,
                    "pv": [],
                }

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
                    trace.append((
                        entry["depth"],
                        entry["pv"][0],
                        line_score(entry),
                    ))

            elif line.startswith("bestmove"):
                parts = line.split()
                best = parts[1] if len(parts) > 1 else None
                break

        first = lines.get(1, {})

        return {
            "best": best,
            "cp": first.get("cp"),
            "mate": first.get("mate"),
            "depth": reached,
            "lines": lines,
            "trace": trace,
        }

    @staticmethod
    def _forced_mate_line(res):
        """
        Find the shortest positive forced mate among searched PV lines.
        A positive mate score means the side to move can force checkmate.
        """
        candidates = []

        for idx, line in res.get("lines", {}).items():
            mate = line.get("mate")
            pv = line.get("pv") or []

            if mate is None or mate <= 0 or not pv:
                continue

            candidates.append((
                mate,
                -line_score(line),
                idx,
                line,
            ))

        if not candidates:
            return None

        candidates.sort(key=lambda item: (item[0], item[1]))

        mate, _, idx, line = candidates[0]

        return {
            "mate": mate,
            "move": line["pv"][0],
            "line": line,
            "index": idx,
        }

    # --------------------------------------------------
    # LEGAL MOVES AND STALEMATE
    # --------------------------------------------------

    def _legal_moves(self, poscmd):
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
                no_move = (
                    len(parts) > 1
                    and parts[1] == "(none)"
                )
                break

        if no_move:
            return "checkmate" if mate0 else "stalemate"

        return None

    # --------------------------------------------------
    # SEARCH QUALITY HELPERS
    # --------------------------------------------------

    @staticmethod
    def _unstable(trace):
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
            return True

        finite = [x for x in scores if abs(x) < 100000]

        if len(finite) >= 3 and max(finite) - min(finite) >= 55:
            return True

        if abs(scores[-1]) < 100000 and max(scores[:-1]) - scores[-1] >= 30:
            return True

        return False

    def _pick_brilliant(self, fen, poscmd, res, window):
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
            line = lines[idx]
            pv = [
                m for m in line["pv"]
                if MOVE_RE.match(m)
            ]

            if not pv or line.get("mate") is not None:
                continue

            score = line_score(line)

            if score < best_score - window:
                continue

            plies = min(len(pv), 6)

            if plies % 2:
                plies -= 1

            if plies < 2:
                continue

            after = self._fen_of(
                self._pos_plus(poscmd, pv[:plies])
            )

            if not after:
                continue

            sacrifice = base - material_diff(after, me_white)

            if sacrifice >= BRILLIANT_MIN_SAC:
                found.append((
                    score,
                    sacrifice,
                    pv[0],
                    line,
                ))

        if not found:
            return None

        found.sort(
            key=lambda item: (item[0], item[1]),
            reverse=True,
        )

        score, sacrifice, move, line = found[0]

        return move, line

    # --------------------------------------------------
    # MAIN ANALYSIS
    # --------------------------------------------------

    def analyse(
        self,
        fen,
        depth,
        movetime,
        searchmoves=None,
        moves=None,
        brilliant=False,
        window=None,
        stalemate_mode=False,
        extend=False,
        ponder=None,
        max_accuracy=False,
    ):
        window = (
            BRILLIANT_WINDOW_CP
            if window is None
            else window
        )

        with self.lock:
            if not self._alive():
                self._start()

            try:
                self._stop_pondering()

                ponder = (
                    PONDER_DEFAULT
                    if ponder is None
                    else ponder
                )

                poscmd, history_used = self._resolve_position(
                    fen,
                    moves,
                )

                if max_accuracy:
                    brilliant = False

                # MultiPV allows the server to compare candidate lines
                # and find forced mates beyond the first PV.
                mpv = max(5, BRILLIANT_MULTIPV)

                first_time = (
                    max(100, int(movetime * 0.65))
                    if extend
                    else movetime
                )

                res = self._search(
                    poscmd,
                    depth,
                    first_time,
                    searchmoves,
                    mpv,
                )

                best = res["best"]
                cp = res["cp"]
                mate = res["mate"]
                reached = res["depth"]

                # Keep the best forced mate found in the first search.
                forced_mate = self._forced_mate_line(res)

                extended = False
                remaining_time = max(0, movetime - first_time)

                if (
                    extend
                    and remaining_time >= 300
                    and best
                    and best != "(none)"
                ):
                    unstable = self._unstable(res["trace"])

                    deeper_depth = min(
                        MAX_DEPTH,
                        depth + (12 if unstable else 6),
                    )

                    r2 = self._search(
                        poscmd,
                        deeper_depth,
                        remaining_time,
                        searchmoves,
                        mpv,
                    )

                    # Preserve a forced mate from either search.
                    mate2 = self._forced_mate_line(r2)

                    if mate2:
                        if (
                            forced_mate is None
                            or mate2["mate"] < forced_mate["mate"]
                        ):
                            forced_mate = mate2

                    if r2["best"] and r2["best"] != "(none)":
                        res = r2
                        best = r2["best"]
                        cp = r2["cp"]
                        mate = r2["mate"]
                        reached = r2["depth"]
                        extended = True

                # --- MATE-FIRST PRIORITY ---
                # A forced mate overrides optional brilliant-move selection.
                mate_priority = False
                sacrifice = False

                if forced_mate:
                    selected_line = forced_mate["line"]

                    best = forced_mate["move"]
                    cp = selected_line.get("cp")
                    mate = selected_line.get("mate")

                    res["chosen_line"] = selected_line
                    mate_priority = True

                # --- BRILLIANT SACRIFICE ---
                if brilliant and best and not mate_priority:
                    pick = self._pick_brilliant(
                        fen,
                        poscmd,
                        res,
                        window,
                    )

                    if pick:
                        move, line = pick

                        sacrifice = True
                        best = move
                        cp = line.get("cp")
                        mate = line.get("mate")

                        res["chosen_line"] = line

                # --- AUTO STALEMATE RESCUE ---
                stalemate_played = False

                if stalemate_mode and best:
                    me_white_now = fen.split(" ")[1] == "w"
                    mat = material_diff(fen, me_white_now)

                    losing = (
                        (cp is not None and cp <= LOSING_CP)
                        or (mate is not None and mate < 0)
                        or (
                            mat <= -3
                            and (cp is None or cp <= -80)
                        )
                    )

                    if losing:
                        candidates = (
                            searchmoves
                            or self._legal_moves(poscmd)
                        )

                        for candidate in candidates:
                            if self._result_after(
                                poscmd,
                                candidate,
                            ) == "stalemate":
                                best = candidate
                                cp = 0
                                mate = None
                                stalemate_played = True
                                sacrifice = False
                                mate_priority = False
                                break

                # --- STALEMATE GUARD ---
                avoided = False

                clearly_winning = (
                    (mate is not None and mate > 0)
                    or (cp is not None and cp >= CLEAR_WIN_CP)
                )

                if (
                    best
                    and clearly_winning
                    and not (mate is not None and mate > 0)
                ):
                    banned = set()

                    for _ in range(4):
                        if self._result_after(
                            poscmd,
                            best,
                        ) != "stalemate":
                            break

                        avoided = True
                        sacrifice = False
                        banned.add(best)

                        pool = (
                            searchmoves
                            or self._legal_moves(poscmd)
                        )

                        others = [
                            move for move in pool
                            if move not in banned
                        ]

                        if not others:
                            break

                        r2 = self._search(
                            poscmd,
                            depth,
                            max(300, movetime // 2),
                            others,
                            mpv,
                        )

                        if not r2["best"] or r2["best"] == "(none)":
                            break

                        best = r2["best"]
                        cp = r2["cp"]
                        mate = r2["mate"]
                        reached = r2["depth"]

                        res = r2
                        res["chosen_line"] = (
                            r2["lines"].get(1, {})
                        )

                # --- PONDERING ---
                if (
                    ponder
                    and best
                    and not sacrifice
                    and not avoided
                    and not stalemate_played
                ):
                    chosen_line = res.get(
                        "chosen_line",
                        res["lines"].get(1, {}),
                    )

                    pv = chosen_line.get("pv") or []

                    if (
                        len(pv) >= 2
                        and pv[0] == best
                        and MOVE_RE.match(pv[1])
                    ):
                        self._start_pondering(
                            poscmd,
                            best,
                            pv[1],
                        )

            except Exception:
                self.pondering = False

                try:
                    self.proc.kill()
                except Exception:
                    pass

                self.proc = None
                raise

        white_to_move = fen.split(" ")[1] == "w"
        sign = 1 if white_to_move else -1

        chosen_line = res.get(
            "chosen_line",
            res.get("lines", {}).get(1, {}),
        )

        return {
            "bestmove": (
                best
                if best and MOVE_RE.match(best)
                else None
            ),
            "eval": (
                None
                if cp is None
                else round(sign * cp / 100.0, 2)
            ),
            "mate": (
                None
                if mate is None
                else sign * mate
            ),
            "depth": reached,
            "stalemate_avoided": avoided,
            "stalemate_played": stalemate_played,
            "sacrifice": sacrifice,
            "history_used": history_used,
            "anti_draw_active": bool(history_used),
            "extended": extended,
            "pondering": self.pondering,
            "mate_priority": mate_priority,
            "principal_variation": chosen_line.get("pv") or [],
        }


engine = Engine()


# --------------------------------------------------
# HTTP ENDPOINT
# --------------------------------------------------

@app.route("/analyse", methods=["POST"])
def analyse_endpoint():
    if TOKEN and request.headers.get("X-Token") != TOKEN:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}

    fen = data.get("fen")

    if not isinstance(fen, str) or not FEN_RE.match(fen.strip()):
        return jsonify({"error": "invalid fen"}), 400

    try:
        depth = int(data.get("depth", DEFAULT_DEPTH))
    except (TypeError, ValueError):
        depth = DEFAULT_DEPTH

    depth = max(1, min(depth, MAX_DEPTH))

    try:
        movetime = int(data.get("movetime", DEFAULT_MOVETIME))
    except (TypeError, ValueError):
        movetime = DEFAULT_MOVETIME

    movetime = max(100, min(movetime, MAX_MS))

    # Optional restricted move list.
    searchmoves = None
    raw = data.get("searchmoves")

    if isinstance(raw, str) and raw.strip():
        parts = raw.split()

        if (
            len(parts) > 256
            or not all(MOVE_RE.match(p) for p in parts)
        ):
            return jsonify({"error": "invalid searchmoves"}), 400

        searchmoves = parts

    # Full game history from the standard starting position.
    moves = None
    raw_moves = data.get("moves")

    if isinstance(raw_moves, str) and raw_moves.strip():
        parts = raw_moves.split()

        if len(parts) <= 800 and all(
            MOVE_RE.match(p) for p in parts
        ):
            moves = parts
        else:
            return jsonify({"error": "invalid moves"}), 400

    # Accept actual JSON booleans only.
    max_accuracy = data.get("max_accuracy") is True
    brilliant = (
        data.get("brilliant") is True
        and not max_accuracy
    )
    stalemate_mode = data.get("stalemate") is True
    extend = data.get("extend", True) is True

    ponder = data.get("ponder")
    ponder = (
        None
        if ponder is None
        else (ponder is True)
    )

    try:
        result = engine.analyse(
            fen.strip(),
            depth,
            movetime,
            searchmoves,
            moves,
            brilliant,
            None,
            stalemate_mode,
            extend,
            ponder,
            max_accuracy,
        )
    except Exception:
        return jsonify({"error": "engine error"}), 500

    if not result["bestmove"]:
        return jsonify({"error": "no legal move"}), 422

    return jsonify(result)


@app.route("/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    print(
        f"Stockfish server on http://{HOST}:{PORT} "
        f"(engine: {ENGINE_PATH})"
    )

    print(
        f"threads: {THREADS}, hash: {HASH_MB} MB, "
        f"max depth: {MAX_DEPTH}, max time: {MAX_MS} ms"
    )

    print(
        f"default search: depth {DEFAULT_DEPTH}, "
        f"{DEFAULT_MOVETIME} ms; adaptive deepening enabled"
    )

    print("search mode: MultiPV candidate comparison enabled")
    print("strength limiting: disabled; Skill Level: 20")
    print("mate-first priority: enabled")
    print("verified move history: enabled")

    if SYZYGY_PATH:
        print(f"Syzygy tablebases: {SYZYGY_PATH}")

    if HOST != "127.0.0.1" and not TOKEN:
        print(
            "WARNING: listening on the network without a TOKEN. "
            "Anyone who can reach this port can use your CPU."
        )

    app.run(
        host=HOST,
        port=PORT,
        threaded=True,
    )
