#!/usr/bin/env python3
"""MateHunter: a UCI engine that drives Stockfish 19 and leans its move choice toward attack.

Stockfish does all search and evaluation. This wrapper adds: an opening book, a shorter-mate
check, and a re-ranking of near-equal MultiPV moves that grows bolder as move 50 approaches.
"""
import os
import random
import shutil
import sys
import threading

import chess
import chess.engine
import chess.polyglot

# Sharp but sound lines (unsound gambits just lose to a 3000 engine).
BOOK_LINES = [
    # White: 1.e4
    "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 g6 Be3 Bg7 f3 O-O Qd2 Nc6 Bc4",   # Yugoslav Attack
    "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Be3 e5 Nb3 Be6 f3 Be7 Qd2 O-O O-O-O",  # English Attack
    "e4 c5 Nf3 Nc6 d4 cxd4 Nxd4 Nf6 Nc3 d6 Bg5 e6 Qd2 a6 O-O-O",        # Richter-Rauzer
    "e4 c5 Nf3 e6 d4 cxd4 Nxd4 Nc6 Nc3 Qc7 Be3 a6 Qd2 Nf6 O-O-O",
    "e4 e5 Nf3 Nc6 d4 exd4 Nxd4 Nf6 Nxc6 bxc6 e5 Qe7 Qe2 Nd5 c4",       # Scotch
    "e4 e5 Nf3 Nf6 Nxe5 d6 Nf3 Nxe4 Nc3 Nxc3 dxc3 Be7 Be3 O-O Qd2 Nd7 O-O-O",
    "e4 e6 d4 d5 Nc3 Bb4 e5 c5 a3 Bxc3+ bxc3 Ne7 Qg4",                   # Winawer
    "e4 c6 d4 d5 e5 Bf5 Nc3 e6 g4 Bg6 Nge2",                             # Caro, g4
    # Black: Najdorf and King's Indian
    "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Bg5 e6 f4 Be7 Qf3 Qc7 O-O-O Nbd7",
    "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Be3 e5 Nb3 Be6",
    "e4 c5 Nc3 d6 f4 g6 Nf3 Bg7 Bc4 Nc6 d3 e6",
    "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6 Nf3 O-O Be2 e5 O-O Nc6 d5 Ne7",
    "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6 f3 O-O Be3 e5 d5 Nh5 Qd2 f5",
    "d4 Nf6 Nf3 g6 c4 Bg7 Nc3 O-O e4 d6 Be2 e5",
    "c4 Nf6 Nc3 g6 e4 d6 d4 Bg7",
    "Nf3 Nf6 c4 g6 Nc3 Bg7 e4 d6 d4 O-O",
]


def build_book():
    book = {}
    for n, line in enumerate(BOOK_LINES):
        board = chess.Board()
        for san in line.split():
            move = board.parse_san(san)
            # Lines 0-7 are White's repertoire, the rest Black's: only store our side's moves.
            if board.turn == (n < 8):
                book.setdefault(board.epd(), []).append(move)
            board.push(move)
    return book


VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


def material(board, color):
    return sum(VALUES[p.piece_type] for p in board.piece_map().values() if p.color == color)


def king_pressure(board, color):
    """How many times `color` attacks the squares around the enemy king."""
    king = board.king(not color)
    zone = chess.SquareSet(chess.BB_KING_ATTACKS[king] | chess.BB_SQUARES[king])
    return sum(len(board.attackers(color, sq)) for sq in zone)


def attack_bonus(board, pv):
    """Style score for a candidate line, in centipawn-like units. A tie-breaker, not an evaluation."""
    us, move = board.turn, pv[0]
    enemy_king = board.king(not us)
    piece = board.piece_type_at(move.from_square)
    after = board.copy(stack=False)
    after.push(move)

    bonus = 0
    if after.is_check():
        bonus += 15
    bonus += 5 * (king_pressure(after, us) - king_pressure(board, us))
    if piece != chess.KING:
        bonus += 3 * (chess.square_distance(move.from_square, enemy_king)
                      - chess.square_distance(move.to_square, enemy_king))
    if piece == chess.PAWN and abs(chess.square_file(move.to_square) - chess.square_file(enemy_king)) <= 1:
        bonus += 8

    # Play out the next few plies to see trades and sacrifices.
    end = board.copy(stack=False)
    for m in pv[:6]:
        end.push(m)
    for kind, cost in ((chess.QUEEN, 40), (chess.ROOK, 15), (chess.KNIGHT, 5), (chess.BISHOP, 5)):
        ours = len(board.pieces(kind, us)) - len(end.pieces(kind, us))
        theirs = len(board.pieces(kind, not us)) - len(end.pieces(kind, not us))
        bonus -= cost * max(0, min(ours, theirs))  # only true trades
    balance = lambda b: material(b, us) - material(b, not us)
    if len(pv) >= 4 and balance(board) - balance(end) >= 2:
        bonus += 20  # sacrifice Stockfish still rates close to best
    heavy = sum(VALUES[p.piece_type] for p in end.piece_map().values() if p.piece_type != chess.PAWN)
    if heavy <= 20:
        bonus -= 25  # heading for an endgame
    return bonus


class MateHunter:
    def __init__(self):
        self.opts = {
            "StockfishPath": os.environ.get("STOCKFISH_PATH") or shutil.which("stockfish") or "stockfish",
            "Threads": max(1, (os.cpu_count() or 2) - 1),
            "Hash": 256,
            "Aggression": 25,
            "Candidates": 3,
            "OwnBook": True,
            "BookFile": "",
            "SyzygyPath": "",
            "Move Overhead": 50,
        }
        self.sf = None
        self.book = build_book()
        self.board = chess.Board()
        self.game = object()
        self.stop_event = threading.Event()
        self.analysis = None
        self.lock = threading.Lock()
        self.worker = None

    # ---------- Stockfish ----------
    def engine(self):
        if self.sf is None:
            self.sf = chess.engine.SimpleEngine.popen_uci(self.opts["StockfishPath"])
            cfg = {"Threads": self.opts["Threads"], "Hash": self.opts["Hash"],
                   "Skill Level": 20, "UCI_LimitStrength": False,
                   "Move Overhead": self.opts["Move Overhead"]}
            if self.opts["SyzygyPath"]:
                cfg["SyzygyPath"] = self.opts["SyzygyPath"]
            self.sf.configure(cfg)
        return self.sf

    def close(self):
        if self.sf:
            self.sf.quit()
            self.sf = None

    def search(self, board, limit, multipv=1, root_moves=None):
        """Run one Stockfish search that `stop` can interrupt."""
        with self.engine().analysis(board, limit, multipv=multipv, root_moves=root_moves,
                                    game=self.game) as analysis:
            with self.lock:
                self.analysis = analysis
                if self.stop_event.is_set():
                    analysis.stop()
            analysis.wait()
            infos = [dict(i) for i in analysis.multipv if i.get("pv") and "score" in i]
        with self.lock:
            self.analysis = None
        return infos

    # ---------- Move choice ----------
    def book_move(self, board):
        if not self.opts["OwnBook"] or board.fullmove_number > 12:
            return None
        if self.opts["BookFile"]:
            try:
                with chess.polyglot.open_reader(self.opts["BookFile"]) as reader:
                    return reader.weighted_choice(board).move
            except (OSError, IndexError):
                pass
        moves = self.book.get(board.epd())
        return random.choice(moves) if moves else None

    def rerank(self, board, infos):
        """Pick the most attacking move among those close enough to Stockfish's best."""
        aggression = self.opts["Aggression"] / 100
        best = infos[0]
        best_cp = best["score"].relative.score(mate_score=100000)
        # Style only matters while the game is contested. Once clearly ahead (or lost), in an
        # endgame, or past move 49, Stockfish's own choice converts best.
        heavy = sum(VALUES[p.piece_type] for p in board.piece_map().values() if p.piece_type != chess.PAWN)
        if (aggression == 0 or best["score"].relative.is_mate() or not -100 <= best_cp < 200
                or heavy <= 20 or board.fullmove_number >= 50):
            return best
        urgency = min(1.0, max(0.0, (board.fullmove_number - 20) / 25))  # 0 at move 20, 1 at 45
        window = aggression * (20 + 60 * urgency)                        # cp we may give up
        floor = -aggression * (60 + 140 * urgency)                       # never gamble below this

        def value(info):
            cp = info["score"].relative.score(mate_score=100000)
            return cp + aggression * (0.5 + urgency) * attack_bonus(board, info["pv"])

        pool = [best]
        for info in infos[1:]:
            cp = info["score"].relative.score(mate_score=100000)
            if cp < best_cp - window or cp < floor:
                continue
            after = board.copy()
            after.push(info["pv"][0])
            if best_cp > 0 and (after.is_stalemate() or after.can_claim_threefold_repetition()):
                continue
            pool.append(info)
        return max(pool, key=value)

    def shorten_mate(self, board, info, seconds, root_moves):
        """Ask `go mate N-1` until no shorter mate turns up in the time allowed."""
        while not self.stop_event.is_set():
            mate = info["score"].relative.mate()
            if mate is None or mate <= 1:
                break
            found = self.search(board, chess.engine.Limit(mate=mate - 1, time=seconds),
                                root_moves=root_moves)
            new = found[0]["score"].relative.mate() if found else None
            if new is None or not 0 < new < mate:
                break
            info = found[0]
        return info

    def budget(self, go, board):
        """Seconds for this move, or None when the GUI set no time limit."""
        if "movetime" in go:
            return max(0.02, (go["movetime"] - self.opts["Move Overhead"]) / 1000)
        clock = go.get("wtime" if board.turn else "btime")
        if clock is None:
            return None
        inc = go.get("winc" if board.turn else "binc", 0)
        left = max(20, clock - self.opts["Move Overhead"])
        togo = go.get("movestogo") or max(15, 45 - board.fullmove_number)  # front-load the middlegame
        return max(0.02, min(left * 0.5, left / togo + inc * 0.75) / 1000)

    def choose(self, board, go, root_moves):
        if not ({"infinite", "mate", "depth", "nodes"} & go.keys()) and not root_moves:
            move = self.book_move(board)
            if move in board.legal_moves:
                print("info string book move", flush=True)
                return move

        seconds = self.budget(go, board)
        if seconds is None and not ({"infinite", "mate", "depth", "nodes"} & go.keys()):
            seconds = 5.0
        limit = chess.engine.Limit(time=None if seconds is None else seconds * 0.85,
                                   depth=go.get("depth"), nodes=go.get("nodes"), mate=go.get("mate"))
        legal = len(root_moves) if root_moves else board.legal_moves.count()
        multipv = 1 if self.opts["Aggression"] == 0 else max(1, min(self.opts["Candidates"], legal))
        infos = self.search(board, limit, multipv, root_moves)
        if not infos:  # stopped before the first line arrived
            return (root_moves or list(board.legal_moves))[0]

        info = self.rerank(board, infos)
        if info["score"].relative.is_mate() and seconds:
            info = self.shorten_mate(board, info, seconds * 0.15, root_moves)

        score = info["score"].relative
        text = f"mate {score.mate()}" if score.is_mate() else f"cp {score.score()}"
        pv = " ".join(board.uci(m) for m in info["pv"])
        print(f"info depth {info.get('depth', 0)} score {text} nodes {info.get('nodes', 0)} pv {pv}",
              flush=True)
        return info["pv"][0]

    # ---------- UCI ----------
    def think(self, board, go, root_moves):
        try:
            if board.is_game_over():
                move = None
            else:
                move = self.choose(board, go, root_moves)
            if "infinite" in go:
                self.stop_event.wait()  # UCI: no bestmove before `stop`
        except Exception as exc:
            print(f"info string error: {exc!r}", flush=True)
            move = next(iter(board.legal_moves), None)
            self.sf = None  # restart Stockfish next move
        print(f"bestmove {board.uci(move) if move else '0000'}", flush=True)

    def stop(self):
        self.stop_event.set()
        with self.lock:
            if self.analysis:
                self.analysis.stop()

    def wait(self):
        if self.worker:
            self.worker.join()

    def set_option(self, words):
        if "name" not in words:
            return
        cut = words.index("value") if "value" in words else len(words)
        name = " ".join(words[words.index("name") + 1:cut]).lower()
        value = " ".join(words[cut + 1:])
        for key, old in self.opts.items():
            if key.lower() == name:
                if isinstance(old, bool):
                    self.opts[key] = value.lower() == "true"
                elif isinstance(old, int):
                    self.opts[key] = int(value)
                else:
                    self.opts[key] = "" if value == "<empty>" else value
                if key not in ("Aggression", "Candidates", "OwnBook", "BookFile"):
                    self.close()  # restart so Stockfish picks it up

    def set_position(self, words):
        cut = words.index("moves") if "moves" in words else len(words)
        board = chess.Board() if words[1] == "startpos" else chess.Board(" ".join(words[2:cut]))
        if not board.is_valid():  # Stockfish 19 exits on invalid positions
            raise ValueError("invalid position")
        for text in words[cut + 1:]:
            board.push_uci(text)
        self.board = board

    def parse_go(self, words):
        go, root, i = {}, [], 1
        numeric = {"wtime", "btime", "winc", "binc", "movestogo", "movetime", "depth", "nodes", "mate"}
        while i < len(words):
            w = words[i]
            if w in numeric and i + 1 < len(words):
                go[w] = int(words[i + 1])
                i += 1
            elif w == "infinite":
                go[w] = True
            elif w == "searchmoves":
                for text in words[i + 1:]:
                    try:
                        root.append(self.board.parse_uci(text))
                        i += 1
                    except ValueError:
                        break
            i += 1
        return go, root or None

    def uci(self):
        print("id name MateHunter (Stockfish 19)\nid author you")
        d = self.opts
        print(f"option name StockfishPath type string default {d['StockfishPath']}")
        print(f"option name Threads type spin default {d['Threads']} min 1 max 1024")
        print("option name Hash type spin default 256 min 1 max 65536")
        print("option name Aggression type spin default 25 min 0 max 100")
        print("option name Candidates type spin default 3 min 1 max 8")
        print("option name OwnBook type check default true")
        print("option name BookFile type string default <empty>")
        print("option name SyzygyPath type string default <empty>")
        print("option name Move Overhead type spin default 50 min 0 max 5000")
        print("uciok", flush=True)

    def loop(self):
        for line in sys.stdin:
            words = line.split()
            if not words:
                continue
            cmd = words[0]
            try:
                if cmd == "uci":
                    self.uci()
                elif cmd == "isready":
                    if not (self.worker and self.worker.is_alive()):
                        self.engine()
                    print("readyok", flush=True)
                elif cmd == "setoption":
                    self.wait()
                    self.set_option(words)
                elif cmd == "ucinewgame":
                    self.wait()
                    self.game = object()
                elif cmd == "position":
                    self.wait()
                    self.set_position(words)
                elif cmd == "go":
                    self.wait()
                    self.stop_event.clear()
                    go, root = self.parse_go(words)
                    self.worker = threading.Thread(target=self.think, args=(self.board.copy(), go, root))
                    self.worker.start()
                elif cmd == "stop":
                    self.stop()
                elif cmd == "quit":
                    break
            except Exception as exc:
                print(f"info string error: {exc!r}", flush=True)
        self.stop()
        self.wait()
        self.close()


if __name__ == "__main__":
    MateHunter().loop()
