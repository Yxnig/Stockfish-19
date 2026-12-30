"""
Small HTTP server around a local Stockfish binary (use the Stockfish 19 build).
Supports standard chess and Fischer Random (Chess960 / UCI_Chess960).
"""
import os
import queue
import re
import subprocess
import threading
import time

from flask import Flask, jsonify, request

try:
    import chess as _chess
except Exception:
    _chess = None

try:
    from mate_classifier_hook import MateClassifierHook as _MateClassifierHook
except Exception:
    _MateClassifierHook = None

ENGINE_PATH = os.environ.get("STOCKFISH_PATH", "stockfish")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5000"))
TOKEN = os.environ.get("TOKEN", "")
MATE_MODEL_PATH = os.environ.get("MATE_MODEL_PATH", "")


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
    try:
        total_mb = _available_memory_mb()
        return max(64, min(4096, int(total_mb * 0.25)))
    except Exception:
        return 128


def _effective_cpus():
    """CPUs this process may really use. os.cpu_count() reports the whole host inside containers."""
    try:
        n = len(os.sched_getaffinity(0))
    except AttributeError:  # Windows, macOS
        n = os.cpu_count() or 1
    for quota_file, period_file in (
        ("/sys/fs/cgroup/cpu.max", None),
        ("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "/sys/fs/cgroup/cpu/cpu.cfs_period_us"),
    ):
        try:
            with open(quota_file) as f:
                parts = f.read().split()
            if period_file:
                with open(period_file) as f:
                    parts.append(f.read().strip())
            quota, period = int(parts[0]), int(parts[1])  # "max" raises ValueError: no limit
            if quota > 0 and period > 0:
                n = min(n, max(1, quota // period))
        except (OSError, ValueError, IndexError):
            pass
    return max(1, n)


THREADS = max(1, min(1024, int(os.environ.get("THREADS", str(_effective_cpus())))))
HASH_MB = int(os.environ.get("HASH", str(default_hash_mb())))
MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "99"))
MAX_MS = int(os.environ.get("MAX_MS", "120000"))
DEFAULT_MOVETIME = int(os.environ.get("DEFAULT_MOVETIME", "12000"))
SYZYGY_PATH = os.environ.get("SYZYGY_PATH", "")
SYZYGY_PROBE_DEPTH = int(os.environ.get("SYZYGY_PROBE_DEPTH", "1"))
SYZYGY_PROBE_LIMIT = int(os.environ.get("SYZYGY_PROBE_LIMIT", "7"))
PONDER_DEFAULT = os.environ.get("PONDER", "1") != "0"
CHESS960_DEFAULT = os.environ.get("CHESS960", "0") == "1"
MOVE_OVERHEAD_MS = int(os.environ.get("MOVE_OVERHEAD", "300"))  # covers network delay in clock mode

CLEAR_WIN_CP = 150
LOSING_CP = -150

# Accepts standard FEN castling rights (KQkq) and Chess960 Shredder/X-FEN rights (e.g. AHah, FAhd).
FEN_RE = re.compile(
    r"^[pnbrqkPNBRQK1-8/]{15,90} [wb] (?:-|[KQkqA-Ha-h]{1,8}) (?:-|[a-h][36])(?: \d{1,3} \d{1,4})?\Z"
)
MOVE_RE = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")
PERFT_RE = re.compile(r"^([a-h][1-8][a-h][1-8][qrbn]?):\s*\d+\s*$")
PIECE_VALUES = {"p": 1, "n": 3, "b": 3, "r": 5, "q": 9}

BRILLIANT_WINDOW_CP = int(os.environ.get("BRILLIANT_WINDOW", "12"))
BRILLIANT_MULTIPV = int(os.environ.get("BRILLIANT_MULTIPV", "5"))
BRILLIANT_MIN_SAC = 2
BRILLIANT_MAX_CP = 900
BRILLIANT_MIN_CP = -150

if os.environ.get("RENDER") and not TOKEN:
    raise SystemExit("Set a TOKEN environment variable in the Render dashboard.")

app = Flask(__name__)


class _NoopHook:
    enabled = False
    calls = 0
    cache_hits = 0
    inference_ms = 0.0

    def reset_stats(self):
        self.calls = 0
        self.cache_hits = 0
        self.inference_ms = 0.0

    def order_moves(self, board, moves, movetime_ms):
        return moves

    def extension_plies(self, board, mate_plies, movetime_ms, used):
        return mate_plies or 0, used


def _init_mate_hook():
    if _MateClassifierHook is None or not MATE_MODEL_PATH or not os.path.exists(MATE_MODEL_PATH):
        return _NoopHook()
    try:
        return _MateClassifierHook(
            weights_path=MATE_MODEL_PATH,
            cache_size=65536,
            order_threshold=0.35,
            ext_threshold=0.85,
            max_extensions_per_request=2,
        )
    except Exception:
        return _NoopHook()


MATE_HOOK = _init_mate_hook()


def material_diff(fen, me_white):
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
    if line.get("mate") is not None:
        m = line["mate"]
        return (100000 - abs(m) * 10) * (1 if m > 0 else -1)
    return line.get("cp") if line.get("cp") is not None else 0


class Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.q = None
        self.pondering = False
        self.ponder_ctx = None
        self.chess960 = CHESS960_DEFAULT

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

    def _apply_chess960_option(self, enabled):
        flag = "true" if enabled else "false"
        self._send(f"setoption name UCI_Chess960 value {flag}")
        self._send("ucinewgame")
        self._send("isready")
        self._wait_for("readyok")
        self.chess960 = bool(enabled)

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
        self.ponder_ctx = None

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
        self._send("setoption name Skill Level value 20")
        self._send("setoption name UCI_LimitStrength value false")
        self._send(f"setoption name Move Overhead value {MOVE_OVERHEAD_MS}")
        if SYZYGY_PATH:
            self._send(f"setoption name SyzygyPath value {SYZYGY_PATH}")
            self._send(f"setoption name SyzygyProbeDepth value {SYZYGY_PROBE_DEPTH}")
            self._send(f"setoption name SyzygyProbeLimit value {SYZYGY_PROBE_LIMIT}")
        self._apply_chess960_option(self.chess960)

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _stop_pondering(self):
        if not self.pondering:
            self.ponder_ctx = None
            return
        self.pondering = False
        self.ponder_ctx = None
        self._send("stop")
        while not self._readline(timeout=15).startswith("bestmove"):
            pass

    def _start_pondering(self, poscmd, best, reply):
        self._send("setoption name MultiPV value 1")
        ponder_pos = self._pos_plus(poscmd, [best, reply])
        self._send(ponder_pos)
        self._send("go infinite")
        self.pondering = True
        self.ponder_ctx = {
            "poscmd": ponder_pos,
            "best": best,
            "reply": reply,
            "started_at": time.monotonic(),
        }

    def _restart(self):
        try:
            if self.proc:
                self.proc.kill()
        except Exception:
            pass
        self.proc = None
        self.ponder_ctx = None
        self._start()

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

    def _resolve_position(self, fen, moves, chess960, start_fen=None):
        """Return (position command, history_used).

        Stockfish 19 exits on an illegal move, so history is checked before it is sent.
        `moves` is the game so far, played from `start_fen` (default: the normal start).
        If it does not lead to `fen`, only `fen` is sent.
        """
        plain = f"position fen {fen}"
        if not moves:
            return plain, False
        root = f"position fen {start_fen}" if start_fen else "position startpos"

        if _chess is not None:
            try:
                board = _chess.Board(start_fen or _chess.STARTING_FEN, chess960=chess960)
                target = _chess.Board(fen, chess960=chess960)
                played = []
                for text in moves:
                    move = board.parse_uci(text)  # raises ValueError if illegal
                    played.append(board.uci(move))  # castling in the form this mode expects
                    board.push(move)
            except ValueError:
                return plain, False
            same = (
                board.board_fen() == target.board_fen()
                and board.turn == target.turn
                and board.clean_castling_rights() == target.clean_castling_rights()
            )
            return (f"{root} moves {' '.join(played)}", True) if same else (plain, False)

        # Without python-chess, let the engine check, and restart it if it dies.
        cmd = f"{root} moves {' '.join(moves)}"
        try:
            got = self._fen_of(cmd)
        except (RuntimeError, OSError):
            self._restart()
            return plain, False
        return (cmd, True) if got and fen_key(got) == fen_key(fen) else (plain, False)

    def _search(self, poscmd, depth, movetime, searchmoves=None, multipv=1, mate_plies=None, clock=None):
        self._send(f"setoption name MultiPV value {multipv}")
        self._send(poscmd)
        if mate_plies is not None:
            go = f"go mate {mate_plies} movetime {movetime}"
        elif clock:
            go = f"go {clock}"  # Stockfish manages its own time
        else:
            go = f"go depth {depth} movetime {movetime}"
        if searchmoves:
            go += " searchmoves " + " ".join(searchmoves)
        self._send(go)

        lines = {}
        trace = []
        reached = 0
        nodes = 0
        nps = 0
        tbhits = 0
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
                m = re.search(r"\bnodes (\d+)", line)
                if m and idx == 1:
                    nodes = int(m.group(1))
                m = re.search(r"\bnps (\d+)", line)
                if m and idx == 1:
                    nps = int(m.group(1))
                m = re.search(r"\btbhits (\d+)", line)
                if m and idx == 1:
                    tbhits = int(m.group(1))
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
        return {
            "best": best,
            "cp": first.get("cp"),
            "mate": first.get("mate"),
            "depth": reached,
            "nodes": nodes,
            "nps": nps,
            "tbhits": tbhits,
            "lines": lines,
            "trace": trace,
        }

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
                no_move = len(parts) > 1 and parts[1] == "(none)"
                break
        if no_move:
            return "checkmate" if mate0 else "stalemate"
        return None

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
            l = lines[idx]
            pv = [m for m in l["pv"] if MOVE_RE.match(m)]
            if not pv or l.get("mate") is not None:
                continue
            sc = line_score(l)
            if sc < best_score - window:
                continue
            plies = min(len(pv), 6)
            if plies % 2:
                plies -= 1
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
        _, _, move, l = found[0]
        return move, l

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
        mate_plies=None,
        use_classifier=False,
        allow_mate_ext=False,
        chess960=None,
        start_fen=None,
        clock=None,
    ):
        window = BRILLIANT_WINDOW_CP if window is None else window
        want_960 = self.chess960 if chess960 is None else bool(chess960)
        with self.lock:
            if not self._alive():
                self.chess960 = want_960
                self._start()
            try:
                ponder_ctx = self.ponder_ctx
                self._stop_pondering()

                if self.chess960 != want_960:
                    self._apply_chess960_option(want_960)

                ponder = PONDER_DEFAULT if ponder is None else ponder
                poscmd, history_used = self._resolve_position(fen, moves, want_960, start_fen)
                ponder_hit = bool(ponder_ctx) and ponder_ctx["poscmd"] == poscmd

                MATE_HOOK.reset_stats()
                ordered_searchmoves = list(searchmoves) if searchmoves else None
                if use_classifier and not max_accuracy and ordered_searchmoves and _chess is not None:
                    board = _chess.Board(fen, chess960=want_960)
                    ordered_searchmoves = MATE_HOOK.order_moves(board, ordered_searchmoves, movetime)

                if max_accuracy or mate_plies is not None:
                    brilliant = False
                mpv = BRILLIANT_MULTIPV if brilliant else 1

                use_extend = extend and mate_plies is None
                effective_movetime = int(movetime * 1.15) if ponder_hit else movetime
                first_time = max(100, int(effective_movetime * 0.65)) if use_extend else effective_movetime
                res = self._search(
                    poscmd, depth, first_time, ordered_searchmoves, mpv,
                    mate_plies=mate_plies, clock=clock,
                )
                best, cp, mate, reached = res["best"], res["cp"], res["mate"], res["depth"]

                extended = False
                ext_used = 0
                remaining_time = max(0, effective_movetime - first_time)
                if use_extend and remaining_time >= 300 and best and best != "(none)":
                    unstable = self._unstable(res["trace"])
                    deeper_depth = min(MAX_DEPTH, depth + (12 if unstable else 6))
                    r2 = self._search(poscmd, deeper_depth, remaining_time, ordered_searchmoves, mpv)
                    if r2["best"] and r2["best"] != "(none)":
                        res = r2
                        best, cp, mate, reached = r2["best"], r2["cp"], r2["mate"], r2["depth"]
                        extended = True

                mate_priority = mate is not None and mate > 0
                if allow_mate_ext and not max_accuracy and mate is not None and _chess is not None:
                    board = _chess.Board(fen, chess960=want_960)
                    ext_plies, ext_used = MATE_HOOK.extension_plies(
                        board, abs(mate), effective_movetime, ext_used
                    )
                    if ext_used > 0:
                        r_ext = self._search(
                            poscmd,
                            min(MAX_DEPTH, reached + 1),
                            min(effective_movetime, 5000),
                            ordered_searchmoves,
                            1,
                            mate_plies=ext_plies,
                        )
                        if r_ext["best"] and r_ext["best"] != "(none)" and r_ext["mate"] is not None:
                            res = r_ext
                            best, cp, mate, reached = r_ext["best"], r_ext["cp"], r_ext["mate"], r_ext["depth"]

                sacrifice = False
                if brilliant and best and not mate_priority:
                    pick = self._pick_brilliant(fen, poscmd, res, window)
                    if pick:
                        move, l = pick
                        sacrifice = True
                        best, cp, mate = move, l.get("cp"), l.get("mate")

                stalemate_played = False
                if stalemate_mode and best and not mate_priority:
                    me_white_now = fen.split(" ")[1] == "w"
                    mat = material_diff(fen, me_white_now)
                    losing = (
                        (cp is not None and cp <= LOSING_CP)
                        or (mate is not None and mate < 0)
                        or (mat <= -3 and (cp is None or cp <= -80))
                    )
                    if losing:
                        for cand in (ordered_searchmoves or self._legal_moves(poscmd)):
                            if self._result_after(poscmd, cand) == "stalemate":
                                best, cp, mate = cand, 0, None
                                stalemate_played = True
                                sacrifice = False
                                break

                avoided = False
                clearly_winning = (mate is not None and mate > 0) or (cp is not None and cp >= CLEAR_WIN_CP)
                if best and clearly_winning and not mate_priority:
                    banned = set()
                    for _ in range(4):
                        if self._result_after(poscmd, best) != "stalemate":
                            break
                        avoided = True
                        sacrifice = False
                        banned.add(best)
                        pool = ordered_searchmoves or self._legal_moves(poscmd)
                        others = [m for m in pool if m not in banned]
                        if not others:
                            break
                        r2 = self._search(poscmd, depth, max(300, effective_movetime // 2), others, 1)
                        if not r2["best"] or r2["best"] == "(none)":
                            break
                        best, cp, mate, reached = r2["best"], r2["cp"], r2["mate"], r2["depth"]

                if ponder and best and not sacrifice and not avoided and not stalemate_played:
                    pv = (res["lines"].get(1) or {}).get("pv") or []
                    if len(pv) >= 2 and pv[0] == best and MOVE_RE.match(pv[1]):
                        self._start_pondering(poscmd, best, pv[1])

                pondering_now = self.pondering
                wasted_extensions = 1 if (ext_used > 0 and mate is None) else 0
                cls_calls = MATE_HOOK.calls
                cls_hits = MATE_HOOK.cache_hits
                cls_ms = round(MATE_HOOK.inference_ms, 3)
            except Exception:
                self.pondering = False
                self.ponder_ctx = None
                try:
                    self.proc.kill()
                except Exception:
                    pass
                self.proc = None
                raise

        white_to_move = fen.split(" ")[1] == "w"
        sign = 1 if white_to_move else -1
        return {
            "bestmove": best if best and MOVE_RE.match(best) else None,
            "eval": None if cp is None else round(sign * cp / 100.0, 2),
            "mate": None if mate is None else sign * mate,
            "depth": reached,
            "nodes": res["nodes"],
            "nps": res["nps"],
            "tbhits": res["tbhits"],
            "stalemate_avoided": avoided,
            "stalemate_played": stalemate_played,
            "sacrifice": sacrifice,
            "history_used": history_used,
            "extended": extended,
            "pondering": pondering_now,
            "ponder_hit": ponder_hit,
            "mate_priority": mate_priority,
            "chess960": want_960,
            "principal_variation": ((res.get("lines", {}).get(1) or {}).get("pv") or []),
            "classifier_calls": cls_calls,
            "classifier_cache_hits": cls_hits,
            "classifier_ms": cls_ms,
            "extensions_used": ext_used,
            "wasted_extensions": wasted_extensions,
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
        movetime = int(data.get("movetime", DEFAULT_MOVETIME))
    except (TypeError, ValueError):
        movetime = DEFAULT_MOVETIME
    movetime = max(100, min(movetime, MAX_MS))

    mate_plies = None
    if "mate" in data and data["mate"] is not None:
        try:
            mate_plies = max(1, min(100, int(data["mate"])))
        except (TypeError, ValueError):
            return jsonify({"error": "invalid mate"}), 400

    searchmoves = None
    raw = data.get("searchmoves")
    if isinstance(raw, str) and raw.strip():
        parts = raw.split()
        if len(parts) > 256 or not all(MOVE_RE.match(p) for p in parts):
            return jsonify({"error": "invalid searchmoves"}), 400
        searchmoves = parts
    elif isinstance(raw, (list, tuple)) and raw:
        parts = [str(p).strip() for p in raw]
        if len(parts) > 256 or not all(MOVE_RE.match(p) for p in parts):
            return jsonify({"error": "invalid searchmoves"}), 400
        searchmoves = parts

    moves = None
    raw_moves = data.get("moves")
    if isinstance(raw_moves, (list, tuple)):
        raw_moves = " ".join(str(m) for m in raw_moves)
    if isinstance(raw_moves, str) and raw_moves.strip():
        parts = raw_moves.split()
        if len(parts) <= 800 and all(MOVE_RE.match(p) for p in parts):
            moves = parts
        else:
            return jsonify({"error": "invalid moves"}), 400

    start_fen = data.get("start_fen")
    if start_fen is not None:
        if not isinstance(start_fen, str) or not FEN_RE.match(start_fen.strip()):
            return jsonify({"error": "invalid start_fen"}), 400
        start_fen = start_fen.strip()

    # A position without exactly one king each makes Stockfish exit, losing its hash.
    for candidate in (fen, start_fen):
        if candidate:
            placement = candidate.split()[0]
            if placement.count("K") != 1 or placement.count("k") != 1:
                return jsonify({"error": "invalid fen"}), 400

    chess960 = data.get("chess960")
    chess960 = None if chess960 is None else (chess960 is True)

    max_accuracy = data.get("max_accuracy") is True
    stalemate_mode = data.get("stalemate") is True
    ponder = data.get("ponder")
    ponder = None if ponder is None else (ponder is True)
    use_classifier = data.get("use_classifier") is True and not max_accuracy
    allow_mate_ext = data.get("allow_mate_ext") is True and not max_accuracy

    # Full strength: the request's depth, brilliant and extend settings are ignored.
    depth = MAX_DEPTH   # a low depth from the client would cap strength
    brilliant = False   # it can choose a sacrifice over the best move
    extend = False      # one full-length search instead of two split ones

    # Optional game clock, in milliseconds
    clock = None
    try:
        times = {k: int(data[k]) for k in ("wtime", "btime", "winc", "binc") if data.get(k) is not None}
    except (TypeError, ValueError):
        return jsonify({"error": "invalid clock"}), 400
    if "wtime" in times and "btime" in times:
        # capped at 10 minutes so one move can't outlast the server's engine timeout
        times = {k: max(100 if k.endswith("time") else 0, min(v, 600000)) for k, v in times.items()}
        clock = " ".join(f"{k} {v}" for k, v in times.items())
        movetime = min(movetime, 1000)  # keeps any follow-up search short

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
            mate_plies=mate_plies,
            use_classifier=use_classifier,
            allow_mate_ext=allow_mate_ext,
            chess960=chess960,
            start_fen=start_fen,
            clock=clock,
        )
    except Exception:
        return jsonify({"error": "engine error"}), 500
    if not result["bestmove"]:
        return jsonify({"error": "no legal move"}), 422
    return jsonify(result)


@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "classifier_enabled": MATE_HOOK.enabled,
        "chess_available": _chess is not None,
        "chess960": engine.chess960,
    })


if __name__ == "__main__":
    print(f"Stockfish server on http://{HOST}:{PORT}  (engine: {ENGINE_PATH})")
    print(f"threads: {THREADS}, hash: {HASH_MB} MB, max depth: {MAX_DEPTH}, max time: {MAX_MS} ms, chess960: {CHESS960_DEFAULT}")
    if SYZYGY_PATH:
        print(f"Syzygy tablebases: {SYZYGY_PATH} (probe depth {SYZYGY_PROBE_DEPTH}, limit {SYZYGY_PROBE_LIMIT})")
    if HOST != "127.0.0.1" and not TOKEN:
        print("WARNING: listening on the network without a TOKEN.")
    app.run(host=HOST, port=PORT, threaded=True)
