"""Stockfish 19 HTTP analysis server.

Install: pip install flask
Run: python stockfish_server.py

Environment:
  STOCKFISH_PATH, HOST, PORT, TOKEN
  THREADS, HASH, MAX_DEPTH, MAX_MS
  DEFAULT_DEPTH, DEFAULT_MOVETIME, SYZYGY_PATH, PONDER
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
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if raw != "max":
                value = int(raw)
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

            status = MemStatus()
            status.dwLength = ctypes.sizeof(status)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            limits.append(status.ullTotalPhys // (1024 * 1024))
        else:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                limits.append(int(f.readline().split()[1]) // 1024)
    except Exception:
        pass

    return min(limits) if limits else 1024


def default_hash_mb():
    return max(64, min(4096, int(_available_memory_mb() * 0.30)))


THREADS = max(1, min(4, int(os.environ.get("THREADS", str(max(1, os.cpu_count() or 1))))) )
HASH_MB = max(16, int(os.environ.get("HASH", str(default_hash_mb()))))
MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "99"))
MAX_MS = int(os.environ.get("MAX_MS", "120000"))
DEFAULT_DEPTH = int(os.environ.get("DEFAULT_DEPTH", "99"))
DEFAULT_MOVETIME = int(os.environ.get("DEFAULT_MOVETIME", "20000"))
SYZYGY_PATH = os.environ.get("SYZYGY_PATH", "")
PONDER_DEFAULT = os.environ.get("PONDER", "1") != "0"

CLEAR_WIN_CP = 150
LOSING_CP = -150
BRILLIANT_WINDOW_CP = int(os.environ.get("BRILLIANT_WINDOW", "12"))
BRILLIANT_MULTIPV = 10
BRILLIANT_MIN_SAC = 2
BRILLIANT_MAX_CP = 900
BRILLIANT_MIN_CP = -150

FEN_RE = re.compile(
    r"^[pnbrqkPNBRQK1-8/]{15,90} [wb] (?:-|[KQkq]{1,4}) "
    r"(?:-|[a-h][36])(?: \d{1,3} \d{1,4})?\Z"
)
MOVE_RE = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")
PIECE_VALUES = {"p": 1, "n": 3, "b": 3, "r": 5, "q": 9}
PERFT_RE = re.compile(r"^([a-h][1-8][a-h][1-8][qrbn]?):\s*\d+\s*$")

if os.environ.get("RENDER") and not TOKEN:
    raise SystemExit("Set a TOKEN environment variable in Render before deploying.")

app = Flask(__name__)


def material_diff(fen, me_white):
    white = black = 0
    for ch in fen.split()[0]:
        value = PIECE_VALUES.get(ch.lower(), 0)
        if ch.isupper():
            white += value
        else:
            black += value
    return white - black if me_white else black - white


def fen_matches(got, requested):
    got_fields = got.split()
    requested_fields = requested.split()
    return len(got_fields) >= len(requested_fields) and got_fields[:len(requested_fields)] == requested_fields


def line_score(line):
    if line.get("mate") is not None:
        mate = line["mate"]
        return (100000 - abs(mate) * 10) * (1 if mate > 0 else -1)
    return line.get("cp") if line.get("cp") is not None else 0


class Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.q = None
        self.pondering = False

    def _send(self, command):
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def _readline(self, timeout=None):
        try:
            line = self.q.get(timeout=timeout or (MAX_MS / 1000.0 + 60))
        except queue.Empty as exc:
            raise RuntimeError("engine timeout") from exc
        if line is None:
            raise RuntimeError("engine process closed")
        return line.strip()

    def _wait_for(self, token):
        while self._readline() != token:
            pass

    def _start(self):
        self.proc = subprocess.Popen(
            [ENGINE_PATH], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )
        self.q = queue.Queue()

        def pump(proc, output_queue):
            try:
                for output_line in proc.stdout:
                    output_queue.put(output_line.rstrip("\r\n"))
            finally:
                output_queue.put(None)

        threading.Thread(target=pump, args=(self.proc, self.q), daemon=True).start()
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
        self.pondering = False

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _stop_pondering(self):
        if not self.pondering:
            return
        self.pondering = False
        self._send("stop")
        while not self._readline(timeout=15).startswith("bestmove"):
            pass

    @staticmethod
    def _pos_plus(poscmd, moves):
        if not moves:
            return poscmd
        return poscmd + " moves " + " ".join(moves)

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
            command = "position startpos moves " + " ".join(moves)
            try:
                actual_fen = self._fen_of(command)
            except RuntimeError:
                self._restart()
                actual_fen = None
            if actual_fen and fen_matches(actual_fen, fen):
                return command, True
        return f"position fen {fen}", False

    def _search(self, poscmd, depth, movetime, searchmoves=None, multipv=1):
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
                match = re.search(r"\bmultipv (\d+)", line)
                index = int(match.group(1)) if match else 1
                entry = {"cp": None, "mate": None, "pv": []}
                depth_match = re.search(r"\bdepth (\d+)", line)
                if depth_match:
                    entry["depth"] = int(depth_match.group(1))
                    if index == 1:
                        reached = entry["depth"]
                cp_match = re.search(r"\bscore cp (-?\d+)", line)
                mate_match = re.search(r"\bscore mate (-?\d+)", line)
                if cp_match:
                    entry["cp"] = int(cp_match.group(1))
                if mate_match:
                    entry["mate"] = int(mate_match.group(1))
                entry["pv"] = line.split(" pv ", 1)[1].split()
                lines[index] = entry
                if index == 1 and entry["pv"] and "depth" in entry:
                    trace.append((entry["depth"], entry["pv"][0], line_score(entry)))
            elif line.startswith("bestmove"):
                parts = line.split()
                best = parts[1] if len(parts) > 1 else None
                break

        first = lines.get(1, {})
        return {"best": best, "cp": first.get("cp"), "mate": first.get("mate"),
                "depth": reached, "lines": lines, "trace": trace}

    @staticmethod
    def _forced_mate_line(result):
        candidates = []
        for index, line in result.get("lines", {}).items():
            mate = line.get("mate")
            pv = line.get("pv") or []
            if mate is not None and mate > 0 and pv:
                candidates.append((mate, -line_score(line), index, line))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        mate, _, index, line = candidates[0]
        return {"mate": mate, "move": line["pv"][0], "line": line, "index": index}

    def _legal_moves(self, poscmd):
        self._send(poscmd)
        self._send("go perft 1")
        moves = []
        while True:
            line = self._readline()
            match = PERFT_RE.match(line)
            if match:
                moves.append(match.group(1))
            elif line.startswith("Nodes searched"):
                break
        return moves

    def _result_after(self, poscmd, move):
        self._send(self._pos_plus(poscmd, [move]))
        self._send("go depth 2")
        mate_zero = False
        no_move = False
        while True:
            line = self._readline()
            if line.startswith("info") and "score mate 0" in line:
                mate_zero = True
            elif line.startswith("bestmove"):
                parts = line.split()
                no_move = len(parts) > 1 and parts[1] == "(none)"
                break
        if no_move:
            return "checkmate" if mate_zero else "stalemate"
        return None

    @staticmethod
    def _unstable(trace):
        by_depth = {depth: (move, score) for depth, move, score in trace}
        depths = sorted(by_depth)
        if len(depths) < 4 or depths[-1] < 10:
            return False
        recent = depths[-5:]
        moves = [by_depth[d][0] for d in recent]
        scores = [by_depth[d][1] for d in recent]
        if len(set(moves[-3:])) > 1:
            return True
        finite = [score for score in scores if abs(score) < 100000]
        if len(finite) >= 3 and max(finite) - min(finite) >= 55:
            return True
        return abs(scores[-1]) < 100000 and max(scores[:-1]) - scores[-1] >= 30

    def _pick_brilliant(self, fen, poscmd, result, window):
        lines = result["lines"]
        if 1 not in lines:
            return None
        best_score = line_score(lines[1])
        if best_score > BRILLIANT_MAX_CP or best_score < BRILLIANT_MIN_CP:
            return None
        me_white = fen.split()[1] == "w"
        starting_material = material_diff(fen, me_white)
        found = []
        for index in sorted(lines):
            line = lines[index]
            pv = [move for move in line.get("pv", []) if MOVE_RE.match(move)]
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
            after_fen = self._fen_of(self._pos_plus(poscmd, pv[:plies]))
            if not after_fen:
                continue
            sacrifice = starting_material - material_diff(after_fen, me_white)
            if sacrifice >= BRILLIANT_MIN_SAC:
                found.append((score, sacrifice, pv[0], line))
        if not found:
            return None
        found.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, move, line = found[0]
        return move, line

    def analyse(self, fen, depth, movetime, searchmoves=None, moves=None,
                brilliant=False, window=None, stalemate_mode=False,
                extend=False, ponder=None, max_accuracy=False):
        window = BRILLIANT_WINDOW_CP if window is None else window
        with self.lock:
            if not self._alive():
                self._start()
            try:
                self._stop_pondering()
                ponder = PONDER_DEFAULT if ponder is None else ponder
                poscmd, history_used = self._resolve_position(fen, moves)
                if max_accuracy:
                    brilliant = False

                # MultiPV 10: compare up to ten candidate move-lines.
                # This broadens candidate coverage but increases CPU cost.
                mpv = 10
                first_time = max(100, int(movetime * 0.65)) if extend else movetime
                result = self._search(poscmd, depth, first_time, searchmoves, mpv)
                best, cp, mate, reached = result["best"], result["cp"], result["mate"], result["depth"]
                forced_mate = self._forced_mate_line(result)

                extended = False
                remaining_time = max(0, movetime - first_time)
                if extend and remaining_time >= 300 and best and best != "(none)":
                    deeper_depth = min(MAX_DEPTH, depth + (12 if self._unstable(result["trace"]) else 6))
                    second = self._search(poscmd, deeper_depth, remaining_time, searchmoves, mpv)
                    second_mate = self._forced_mate_line(second)
                    if second_mate and (forced_mate is None or second_mate["mate"] < forced_mate["mate"]):
                        forced_mate = second_mate
                    if second["best"] and second["best"] != "(none)":
                        result = second
                        best, cp, mate, reached = second["best"], second["cp"], second["mate"], second["depth"]
                        extended = True

                mate_priority = forced_mate is not None
                sacrifice = False
                if forced_mate:
                    chosen_line = forced_mate["line"]
                    best = forced_mate["move"]
                    cp, mate = chosen_line.get("cp"), chosen_line.get("mate")
                    result["chosen_line"] = chosen_line

                if brilliant and best and not mate_priority:
                    pick = self._pick_brilliant(fen, poscmd, result, window)
                    if pick:
                        best, chosen_line = pick
                        cp, mate = chosen_line.get("cp"), chosen_line.get("mate")
                        sacrifice = True
                        result["chosen_line"] = chosen_line

                stalemate_played = False
                if stalemate_mode and best:
                    me_white = fen.split()[1] == "w"
                    material = material_diff(fen, me_white)
                    losing = ((cp is not None and cp <= LOSING_CP)
                              or (mate is not None and mate < 0)
                              or (material <= -3 and (cp is None or cp <= -80)))
                    if losing:
                        candidates = searchmoves or self._legal_moves(poscmd)
                        for candidate in candidates:
                            if self._result_after(poscmd, candidate) == "stalemate":
                                best, cp, mate = candidate, 0, None
                                stalemate_played = True
                                sacrifice = False
                                mate_priority = False
                                result.pop("chosen_line", None)
                                break

                avoided = False
                clearly_winning = ((mate is not None and mate > 0)
                                   or (cp is not None and cp >= CLEAR_WIN_CP))
                if best and clearly_winning and not (mate is not None and mate > 0):
                    banned = set()
                    for _ in range(4):
                        if self._result_after(poscmd, best) != "stalemate":
                            break
                        avoided = True
                        sacrifice = False
                        banned.add(best)
                        pool = searchmoves or self._legal_moves(poscmd)
                        alternatives = [move for move in pool if move not in banned]
                        if not alternatives:
                            break
                        alternative_result = self._search(poscmd, depth, max(300, movetime // 2), alternatives, mpv)
                        if not alternative_result["best"] or alternative_result["best"] == "(none)":
                            break
                        result = alternative_result
                        best, cp, mate, reached = (alternative_result["best"], alternative_result["cp"],
                                                   alternative_result["mate"], alternative_result["depth"])
                        result["chosen_line"] = result["lines"].get(1, {})

                if ponder and best and not sacrifice and not avoided and not stalemate_played:
                    chosen = result.get("chosen_line", result.get("lines", {}).get(1, {}))
                    pv = chosen.get("pv") or []
                    if len(pv) >= 2 and pv[0] == best and MOVE_RE.match(pv[1]):
                        self._start_pondering(poscmd, best, pv[1])
            except Exception:
                self.pondering = False
                try:
                    if self.proc:
                        self.proc.kill()
                except Exception:
                    pass
                self.proc = None
                raise

        side_to_move_white = fen.split()[1] == "w"
        score_sign = 1 if side_to_move_white else -1
        chosen_line = result.get("chosen_line", result.get("lines", {}).get(1, {}))
        return {
            "bestmove": best if best and MOVE_RE.match(best) else None,
            "eval": None if cp is None else round(score_sign * cp / 100.0, 2),
            "mate": None if mate is None else score_sign * mate,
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

    searchmoves = None
    raw_searchmoves = data.get("searchmoves")
    if isinstance(raw_searchmoves, str) and raw_searchmoves.strip():
        parts = raw_searchmoves.split()
        if len(parts) > 256 or not all(MOVE_RE.match(move) for move in parts):
            return jsonify({"error": "invalid searchmoves"}), 400
        searchmoves = parts

    moves = None
    raw_moves = data.get("moves")
    if isinstance(raw_moves, str) and raw_moves.strip():
        parts = raw_moves.split()
        if len(parts) > 800 or not all(MOVE_RE.match(move) for move in parts):
            return jsonify({"error": "invalid moves"}), 400
        moves = parts

    max_accuracy = data.get("max_accuracy") is True
    brilliant = data.get("brilliant") is True and not max_accuracy
    stalemate_mode = data.get("stalemate") is True
    extend = data.get("extend", True) is True
    ponder_value = data.get("ponder")
    ponder = None if ponder_value is None else ponder_value is True

    try:
        result = engine.analyse(
            fen.strip(), depth, movetime, searchmoves, moves, brilliant,
            None, stalemate_mode, extend, ponder, max_accuracy,
        )
    except Exception as exc:
        app.logger.exception("Stockfish analysis failed")
        return jsonify({"error": "engine error"}), 500

    if not result["bestmove"]:
        return jsonify({"error": "no legal move"}), 422
    return jsonify(result)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "multipv": 10})


if __name__ == "__main__":
    print(f"Stockfish server on http://{HOST}:{PORT} (engine: {ENGINE_PATH})")
    print(f"Threads: {THREADS}; Hash: {HASH_MB} MB; MultiPV: 10")
    print(f"Max depth: {MAX_DEPTH}; max time: {MAX_MS} ms")
    print(f"Default search: depth {DEFAULT_DEPTH}; {DEFAULT_MOVETIME} ms")
    print("Mate-first candidate selection: enabled")
    print("Verified move history: enabled")
    if SYZYGY_PATH:
        print(f"Syzygy tablebases: {SYZYGY_PATH}")
    if HOST != "127.0.0.1" and not TOKEN:
        print("WARNING: network listener has no TOKEN authentication")
    app.run(host=HOST, port=PORT, threaded=True)
