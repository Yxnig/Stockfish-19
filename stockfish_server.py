"""
Stockfish 19 HTTP Analysis Server

Features:
- Full-strength Stockfish (no artificial Elo restriction)
- WDL win/draw/loss probabilities
- MultiPV brilliant-move search
- Anti-repetition using game history
- Forced-mate priority
- Adaptive deeper analysis
- Pondering
- Bullet mode
- Stalemate protection
- Optional Syzygy tablebases
- Render token authentication

Install:
    pip install flask

Run:
    python stockfish_server.py
"""

import os
import queue
import re
import subprocess
import threading

from flask import Flask, jsonify, request


# ============================================================
# CONFIGURATION
# ============================================================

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
        with open(
            "/sys/fs/cgroup/memory/memory.limit_in_bytes",
            "r"
        ) as f:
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
                    ("ullAvailTotal", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = MemStatus()
            st.dwLength = ctypes.sizeof(MemStatus)

            ctypes.windll.kernel32.GlobalMemoryStatusEx(
                ctypes.byref(st)
            )

            limits.append(
                st.ullTotalPhys // (1024 * 1024)
            )

        else:
            with open("/proc/meminfo") as f:
                limits.append(
                    int(f.readline().split()[1]) // 1024
                )

    except Exception:
        pass

    return min(limits) if limits else 1024


def default_hash_mb():
    try:
        return max(
            64,
            min(4096, int(_available_memory_mb() * 0.30))
        )
    except Exception:
        return 256


THREADS = max(
    1,
    min(
        4,
        int(os.environ.get(
            "THREADS",
            str(max(1, os.cpu_count() or 1))
        ))
    )
)

HASH_MB = int(
    os.environ.get("HASH", str(default_hash_mb()))
)

# MAXIMUM DEPTH: 24
MAX_DEPTH = max(
    1,
    min(24, int(os.environ.get("MAX_DEPTH", "24")))
)

MAX_MS = int(
    os.environ.get("MAX_MS", "120000")
)

DEFAULT_DEPTH = max(
    1,
    min(
        MAX_DEPTH,
        int(os.environ.get("DEFAULT_DEPTH", "24"))
    )
)

DEFAULT_MOVETIME = int(
    os.environ.get("DEFAULT_MOVETIME", "20000")
)

BULLET_MOVETIME = max(
    100,
    int(os.environ.get("BULLET_MOVETIME", "500"))
)

# BULLET MAXIMUM DEPTH: 24
BULLET_MAX_DEPTH = max(
    1,
    min(
        MAX_DEPTH,
        int(os.environ.get("BULLET_MAX_DEPTH", "24"))
    )
)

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

MOVE_RE = re.compile(
    r"^[a-h][1-8][a-h][1-8][qrbn]?$"
)

PIECE_VALUES = {
    "p": 1,
    "n": 3,
    "b": 3,
    "r": 5,
    "q": 9
}

BRILLIANT_WINDOW_CP = int(
    os.environ.get("BRILLIANT_WINDOW", "12")
)

BRILLIANT_MULTIPV = int(
    os.environ.get("BRILLIANT_MULTIPV", "5")
)

BRILLIANT_MIN_SAC = 2
BRILLIANT_MAX_CP = 900
BRILLIANT_MIN_CP = -150

PERFT_RE = re.compile(
    r"^([a-h][1-8][a-h][1-8][qrbn]?):\s*\d+\s*$"
)


# ============================================================
# SECURITY
# ============================================================

if os.environ.get("RENDER") and not TOKEN:
    raise SystemExit(
        "Set a TOKEN environment variable in Render."
    )


app = Flask(__name__)


# ============================================================
# CHESS HELPERS
# ============================================================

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
    return " ".join(fen.split(" ")[:3])


def line_score(line):
    if line.get("mate") is not None:
        mate = line["mate"]

        return (
            100000 - abs(mate) * 10
        ) * (1 if mate > 0 else -1)

    return (
        line.get("cp")
        if line.get("cp") is not None
        else 0
    )


def wdl_to_percent(wdl):
    if not isinstance(wdl, (list, tuple)) or len(wdl) != 3:
        return None

    try:
        win, draw, loss = [
            max(0, int(x))
            for x in wdl
        ]
    except (TypeError, ValueError):
        return None

    total = win + draw + loss

    if total <= 0:
        return None

    return {
        "win": round(win * 100.0 / total, 1),
        "draw": round(draw * 100.0 / total, 1),
        "loss": round(loss * 100.0 / total, 1)
    }


def wdl_for_white(wdl, white_to_move):
    if not wdl:
        return None

    if white_to_move:
        return dict(wdl)

    return {
        "win": wdl["loss"],
        "draw": wdl["draw"],
        "loss": wdl["win"]
    }


# ============================================================
# STOCKFISH ENGINE
# ============================================================

class Engine:

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.q = None
        self.pondering = False

    # --------------------------------------------------------
    # UCI COMMUNICATION
    # --------------------------------------------------------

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
            bufsize=1
        )

        self.q = queue.Queue()
        self.pondering = False

        def pump(proc, output_queue):
            try:
                for line in proc.stdout:
                    output_queue.put(
                        line.rstrip("\r\n")
                    )
            except Exception:
                pass

            output_queue.put(None)

        threading.Thread(
            target=pump,
            args=(self.proc, self.q),
            daemon=True
        ).start()

        self._send("uci")
        self._wait_for("uciok")

        self._send(
            f"setoption name Threads value {THREADS}"
        )

        self._send(
            f"setoption name Hash value {HASH_MB}"
        )

        self._send("setoption name Skill Level value 20")
        self._send("setoption name UCI_LimitStrength value false")
        self._send("setoption name UCI_ShowWDL value true")
        self._send("setoption name Move Overhead value 30")

        if SYZYGY_PATH:
            self._send(
                f"setoption name SyzygyPath value {SYZYGY_PATH}"
            )

        self._send("isready")
        self._wait_for("readyok")

    def _alive(self):
        return (
            self.proc is not None
            and self.proc.poll() is None
        )

    def _stop_pondering(self):
        if not self.pondering:
            return

        self.pondering = False
        self._send("stop")

        while not self._readline(timeout=15).startswith("bestmove"):
            pass

    def _start_pondering(self, poscmd, best, reply):
        self._send("setoption name MultiPV value 1")

        self._send(
            self._pos_plus(poscmd, [best, reply])
        )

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

    # --------------------------------------------------------
    # POSITION HELPERS
    # --------------------------------------------------------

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
        if moves:
            cmd = (
                "position startpos moves "
                + " ".join(moves)
            )

            try:
                got = self._fen_of(cmd)
            except RuntimeError:
                self._restart()
                got = None

            if got and fen_key(got) == fen_key(fen):
                return cmd, True

        return f"position fen {fen}", False

    # --------------------------------------------------------
    # SEARCH
    # --------------------------------------------------------

    def _search(
        self,
        poscmd,
        depth,
        movetime,
        searchmoves=None,
        multipv=1
    ):
        depth = max(
            1,
            min(int(depth), MAX_DEPTH)
        )

        self._send(
            f"setoption name MultiPV value {multipv}"
        )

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

            if (
                line.startswith("info")
                and " score " in line
                and " pv " in line
            ):
                mi = re.search(
                    r"\bmultipv (\d+)",
                    line
                )

                idx = int(mi.group(1)) if mi else 1

                entry = {
                    "cp": None,
                    "mate": None,
                    "pv": [],
                    "wdl": None
                }

                m = re.search(
                    r"\bdepth (\d+)",
                    line
                )

                if m:
                    entry["depth"] = int(m.group(1))

                    if idx == 1:
                        reached = entry["depth"]

                m = re.search(
                    r"\bscore cp (-?\d+)",
                    line
                )

                if m:
                    entry["cp"] = int(m.group(1))

                m = re.search(
                    r"\bscore mate (-?\d+)",
                    line
                )

                if m:
                    entry["mate"] = int(m.group(1))

                m = re.search(
                    r"\bwdl (\d+) (\d+) (\d+)",
                    line
                )

                if m:
                    entry["wdl"] = [
                        int(m.group(1)),
                        int(m.group(2)),
                        int(m.group(3))
                    ]

                entry["pv"] = (
                    line.split(" pv ", 1)[1].split()
                )

                lines[idx] = entry

                if (
                    idx == 1
                    and entry["pv"]
                    and "depth" in entry
                ):
                    trace.append((
                        entry["depth"],
                        entry["pv"][0],
                        line_score(entry)
                    ))

            elif line.startswith("bestmove"):
                parts = line.split()

                best = (
                    parts[1]
                    if len(parts) > 1
                    else None
                )

                break

        first = lines.get(1, {})

        return {
            "best": best,
            "cp": first.get("cp"),
            "mate": first.get("mate"),
            "wdl": first.get("wdl"),
            "depth": reached,
            "lines": lines,
            "trace": trace
        }

    # --------------------------------------------------------
    # LEGAL MOVE HELPERS
    # --------------------------------------------------------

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
        self._send(
            self._pos_plus(poscmd, [move])
        )

        self._send("go depth 2")

        mate0 = False
        no_move = False

        while True:
            line = self._readline()

            if (
                line.startswith("info")
                and "score mate 0" in line
            ):
                mate0 = True

            elif line.startswith("bestmove"):
                parts = line.split()

                no_move = (
                    len(parts) > 1
                    and parts[1] == "(none)"
                )

                break

        if no_move:
            return (
                "checkmate"
                if mate0
                else "stalemate"
            )

        return None

    # --------------------------------------------------------
    # SEARCH STABILITY
    # --------------------------------------------------------

    @staticmethod
    def _unstable(trace):
        by_depth = {}

        for depth, move, score in trace:
            by_depth[depth] = (move, score)

        depths = sorted(by_depth)

        if len(depths) < 4 or depths[-1] < 10:
            return False

        last = depths[-5:]

        moves = [
            by_depth[d][0]
            for d in last
        ]

        scores = [
            by_depth[d][1]
            for d in last
        ]

        if len(set(moves[-3:])) > 1:
            return True

        finite = [
            x for x in scores
            if abs(x) < 100000
        ]

        if len(finite) >= 3:
            if max(finite) - min(finite) >= 55:
                return True

        if abs(scores[-1]) < 100000:
            if max(scores[:-1]) - scores[-1] >= 30:
                return True

        return False

    # --------------------------------------------------------
    # BRILLIANT MOVE SEARCH
    # --------------------------------------------------------

    def _pick_brilliant(self, fen, poscmd, res, window):
        lines = res["lines"]

        if 1 not in lines:
            return None

        best_score = line_score(lines[1])

        if (
            best_score > BRILLIANT_MAX_CP
            or best_score < BRILLIANT_MIN_CP
        ):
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
                self._pos_plus(
                    poscmd,
                    pv[:plies]
                )
            )

            if not after:
                continue

            sacrifice = (
                base - material_diff(after, me_white)
            )

            if sacrifice >= BRILLIANT_MIN_SAC:
                found.append((
                    score,
                    sacrifice,
                    pv[0],
                    line
                ))

        if not found:
            return None

        found.sort(
            key=lambda f: (f[0], f[1]),
            reverse=True
        )

        score, sacrifice, move, line = found[0]

        return move, line

    # ========================================================
    # PUBLIC ANALYSIS
    # ========================================================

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
        bullet_mode=False
    ):

        depth = max(
            1,
            min(int(depth), MAX_DEPTH)
        )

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

                # Bullet mode.
                if bullet_mode:
                    depth = min(
                        depth,
                        BULLET_MAX_DEPTH
                    )

                    movetime = min(
                        movetime,
                        BULLET_MOVETIME
                    )

                    brilliant = False
                    extend = False
                    ponder = False
                    stalemate_mode = False

                poscmd, history_used = self._resolve_position(
                    fen,
                    moves
                )

                if max_accuracy:
                    brilliant = False

                mpv = (
                    BRILLIANT_MULTIPV
                    if brilliant
                    else 1
                )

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
                    mpv
                )

                best = res["best"]
                cp = res["cp"]
                mate = res["mate"]
                reached = res["depth"]

                extended = False

                remaining_time = max(
                    0,
                    movetime - first_time
                )

                if (
                    extend
                    and remaining_time >= 300
                    and best
                    and best != "(none)"
                ):
                    unstable = self._unstable(
                        res["trace"]
                    )

                    deeper_depth = min(
                        MAX_DEPTH,
                        depth + (15 if unstable else 6)
                    )

                    r2 = self._search(
                        poscmd,
                        deeper_depth,
                        remaining_time,
                        searchmoves,
                        mpv
                    )

                    if (
                        r2["best"]
                        and r2["best"] != "(none)"
                    ):
                        res = r2

                        best = r2["best"]
                        cp = r2["cp"]
                        mate = r2["mate"]
                        reached = r2["depth"]

                        extended = True

                # Forced mate priority.
                mate_priority = (
                    mate is not None
                    and mate > 0
                )

                sacrifice = False

                if brilliant and best and not mate_priority:
                    pick = self._pick_brilliant(
                        fen,
                        poscmd,
                        res,
                        window
                    )

                    if pick:
                        move, line = pick

                        sacrifice = True
                        best = move
                        cp = line.get("cp")
                        mate = line.get("mate")

                # Auto-stalemate rescue.
                stalemate_played = False

                if stalemate_mode and best:
                    me_white_now = (
                        fen.split(" ")[1] == "w"
                    )

                    mat = material_diff(
                        fen,
                        me_white_now
                    )

                    losing = (
                        (
                            cp is not None
                            and cp <= LOSING_CP
                        )
                        or (
                            mate is not None
                            and mate < 0
                        )
                        or (
                            mat <= -3
                            and (
                                cp is None
                                or cp <= -80
                            )
                        )
                    )

                    if losing:
                        for cand in (
                            searchmoves
                            or self._legal_moves(poscmd)
                        ):
                            if self._result_after(
                                poscmd,
                                cand
                            ) == "stalemate":

                                best = cand
                                cp = 0
                                mate = None

                                stalemate_played = True
                                sacrifice = False
                                break

                # Stalemate guard.
                avoided = False

                clearly_winning = (
                    (
                        mate is not None
                        and mate > 0
                    )
                    or (
                        cp is not None
                        and cp >= CLEAR_WIN_CP
                    )
                )

                if (
                    best
                    and clearly_winning
                    and not (
                        mate is not None
                        and mate > 0
                    )
                ):
                    banned = set()

                    for _ in range(4):

                        if self._result_after(
                            poscmd,
                            best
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
                            m for m in pool
                            if m not in banned
                        ]

                        if not others:
                            break

                        r2 = self._search(
                            poscmd,
                            depth,
                            max(300, movetime // 2),
                            others,
                            1
                        )

                        if (
                            not r2["best"]
                            or r2["best"] == "(none)"
                        ):
                            break

                        best = r2["best"]
                        cp = r2["cp"]
                        mate = r2["mate"]
                        reached = r2["depth"]

                        res = r2

                # Pondering.
                if (
                    ponder
                    and best
                    and not sacrifice
                    and not avoided
                    and not stalemate_played
                ):
                    pv = (
                        res.get("lines", {}).get(1) or {}
                    ).get("pv") or []

                    if (
                        len(pv) >= 2
                        and pv[0] == best
                        and MOVE_RE.match(pv[1])
                    ):
                        self._start_pondering(
                            poscmd,
                            best,
                            pv[1]
                        )

            except Exception:
                self.pondering = False

                try:
                    self.proc.kill()
                except Exception:
                    pass

                self.proc = None
                raise

        # ====================================================
        # FINAL EVALUATION AND WDL
        # ====================================================

        white_to_move = (
            fen.split(" ")[1] == "w"
        )

        sign = 1 if white_to_move else -1

        raw_wdl = res.get("wdl")

        wdl_side = wdl_to_percent(raw_wdl)

        wdl_white = wdl_for_white(
            wdl_side,
            white_to_move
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
            "extended": extended,
            "pondering": self.pondering,

            "mate_priority": bool(
                mate is not None
                and mate > 0
            ),

            "principal_variation": (
                (
                    res.get("lines", {}).get(1) or {}
                ).get("pv") or []
            ),

            "bullet_mode": bool(bullet_mode),

            "wdl": wdl_side,
            "white_wdl": wdl_white,

            "win_probability": (
                wdl_side["win"]
                if wdl_side
                else None
            ),

            "draw_probability": (
                wdl_side["draw"]
                if wdl_side
                else None
            ),

            "loss_probability": (
                wdl_side["loss"]
                if wdl_side
                else None
            )
        }


# ============================================================
# CREATE ENGINE
# ============================================================

engine = Engine()


# ============================================================
# HTTP ENDPOINT
# ============================================================

@app.route("/analyse", methods=["POST"])
def analyse_endpoint():

    if (
        TOKEN
        and request.headers.get("X-Token") != TOKEN
    ):
        return jsonify({
            "error": "unauthorized"
        }), 401

    data = request.get_json(silent=True) or {}

    fen = data.get("fen")

    if (
        not isinstance(fen, str)
        or not FEN_RE.match(fen.strip())
    ):
        return jsonify({
            "error": "invalid fen"
        }), 400

    # Bullet mode.
    bullet_mode = (
        data.get("bullet") is True
        or data.get("bullet_mode") is True
        or str(
            data.get("mode", "")
        ).strip().lower() == "bullet"
    )

    try:
        depth = int(
            data.get("depth", DEFAULT_DEPTH)
        )
    except (TypeError, ValueError):
        depth = DEFAULT_DEPTH

    depth = max(
        1,
        min(depth, MAX_DEPTH)
    )

    try:
        movetime = int(
            data.get("movetime", DEFAULT_MOVETIME)
        )
    except (TypeError, ValueError):
        movetime = DEFAULT_MOVETIME

    movetime = max(
        100,
        min(movetime, MAX_MS)
    )

    if bullet_mode:
        depth = min(
            depth,
            BULLET_MAX_DEPTH
        )

        movetime = min(
            movetime,
            BULLET_MOVETIME
        )

    # Search moves.
    searchmoves = None

    raw = data.get("searchmoves")

    if isinstance(raw, str) and raw.strip():
        parts = raw.split()

        if (
            len(parts) > 256
            or not all(
                MOVE_RE.match(p)
                for p in parts
            )
        ):
            return jsonify({
                "error": "invalid searchmoves"
            }), 400

        searchmoves = parts

    # Move history.
    moves = None

    raw_moves = data.get("moves")

    if isinstance(raw_moves, str) and raw_moves.strip():
        parts = raw_moves.split()

        if (
            len(parts) <= 800
            and all(
                MOVE_RE.match(p)
                for p in parts
            )
        ):
            moves = parts
        else:
            return jsonify({
                "error": "invalid moves"
            }), 400

    # Boolean options.
    max_accuracy = (
        data.get("max_accuracy") is True
    )

    brilliant = (
        data.get("brilliant") is True
        and not max_accuracy
    )

    stalemate_mode = (
        data.get("stalemate") is True
    )

    extend = (
        data.get("extend", True) is True
        and not bullet_mode
    )

    ponder = data.get("ponder")

    ponder = (
        None
        if ponder is None
        else ponder is True
    )

    if bullet_mode:
        brilliant = False
        stalemate_mode = False
        ponder = False

    # Run analysis.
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
            bullet_mode
        )

    except Exception as exc:
        app.logger.exception(
            "Stockfish analysis failed: %s",
            exc
        )

        return jsonify({
            "error": "engine error"
        }), 500

    if not result["bestmove"]:
        return jsonify({
            "error": "no legal move"
        }), 422

    return jsonify(result)


# ============================================================
# HEALTH CHECK
# ============================================================

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "ok": True,
        "status": "awake",
        "engine": "Stockfish 19",
        "full_strength": True,
        "wdl_enabled": True,
        "max_depth": MAX_DEPTH,
        "default_depth": DEFAULT_DEPTH,
        "bullet_max_depth": BULLET_MAX_DEPTH
    })


# ============================================================
# START SERVER
# ============================================================

if __name__ == "__main__":

    print(
        f"Stockfish server on http://{HOST}:{PORT}"
    )

    print(
        f"Engine: {ENGINE_PATH}"
    )

    print(
        f"Threads: {THREADS}"
    )

    print(
        f"Hash: {HASH_MB} MB"
    )

    print(
        f"Max depth: {MAX_DEPTH}"
    )

    print(
        f"Max time: {MAX_MS} ms"
    )

    print(
        f"Default search: depth {DEFAULT_DEPTH}, "
        f"{DEFAULT_MOVETIME} ms"
    )

    print(
        f"Bullet profile: {BULLET_MOVETIME} ms, "
        f"max depth {BULLET_MAX_DEPTH}"
    )

    print("Strength limiting: disabled")
    print("Skill Level: 20")
    print("WDL reporting: enabled")
    print("Forced-mate priority: enabled")
    print("Adaptive deepening: enabled")

    if SYZYGY_PATH:
        print(
            f"Syzygy tablebases: {SYZYGY_PATH}"
        )

    if HOST != "127.0.0.1" and not TOKEN:
        print(
            "WARNING: listening on the network without TOKEN!"
        )

    app.run(
        host=HOST,
        port=PORT,
        threaded=True
    )
