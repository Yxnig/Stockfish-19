"""Play two analysis servers against each other and report the Elo difference of A over B.

  A: PORT=5001 python stockfish_server.py
  B: PORT=5002 python stockfish_server_old.py
  python match.py http://127.0.0.1:5001 http://127.0.0.1:5002 --games 200

Needs: pip install chess
"""
import argparse
import json
import math
import os
import urllib.request

import chess

OPENINGS = [
    "e2e4 e7e5 g1f3 b8c6 f1b5 a7a6", "e2e4 e7e5 g1f3 b8c6 f1c4 f8c5",
    "e2e4 c7c5 g1f3 d7d6 d2d4 c5d4", "e2e4 c7c5 g1f3 b8c6 d2d4 c5d4",
    "e2e4 e7e6 d2d4 d7d5 b1c3 g8f6", "e2e4 c7c6 d2d4 d7d5 e4e5 c8f5",
    "e2e4 d7d6 d2d4 g8f6 b1c3 g7g6", "e2e4 d7d5 e4d5 d8d5 b1c3 d5a5",
    "d2d4 d7d5 c2c4 e7e6 b1c3 g8f6", "d2d4 d7d5 c2c4 c7c6 g1f3 g8f6",
    "d2d4 g8f6 c2c4 g7g6 b1c3 f8g7", "d2d4 g8f6 c2c4 e7e6 b1c3 f8b4",
    "d2d4 g8f6 c2c4 c7c5 d4d5 b7b5", "d2d4 f7f5 g2g3 g8f6 f1g2 g7g6",
    "c2c4 e7e5 b1c3 g8f6 g1f3 b8c6", "c2c4 c7c5 g1f3 g8f6 b1c3 b8c6",
    "g1f3 d7d5 g2g3 g8f6 f1g2 c7c6", "e2e4 e7e5 f2f4 e5f4 g1f3 g7g5",
    "e2e4 g7g6 d2d4 f8g7 b1c3 d7d6", "d2d4 d7d5 c1f4 g8f6 e2e3 c7c5",
]


def ask(url, board, history, movetime):
    body = {"fen": board.fen(), "moves": history, "movetime": movetime, "ponder": False}
    headers = {"Content-Type": "application/json"}
    if os.environ.get("TOKEN"):
        headers["X-Token"] = os.environ["TOKEN"]
    req = urllib.request.Request(url + "/analyse", json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=movetime / 1000 + 60) as resp:
        return json.load(resp)["bestmove"]


def play(white, black, opening, movetime):
    """Return White's score: 1, 0.5 or 0. A server error or illegal move loses."""
    board, history = chess.Board(), []
    for uci in opening.split():
        board.push_uci(uci)
        history.append(uci)
    while not board.is_game_over(claim_draw=True) and board.ply() < 400:
        url = white if board.turn else black
        try:
            move = chess.Move.from_uci(ask(url, board, history, movetime))
            if move not in board.legal_moves:
                raise ValueError(f"illegal move {move}")
        except Exception as error:
            print(f"  {url} failed at {board.fen()}: {error}")
            return 0.0 if board.turn else 1.0
        history.append(move.uci())
        board.push(move)
    return {"1-0": 1.0, "0-1": 0.0}.get(board.result(claim_draw=True), 0.5)


def elo(score):
    score = min(max(score, 0.001), 0.999)
    return -400 * math.log10(1 / score - 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--games", type=int, default=200)
    ap.add_argument("--movetime", type=int, default=1000)
    args = ap.parse_args()
    results = []
    for game in range(args.games):
        opening = OPENINGS[(game // 2) % len(OPENINGS)]  # each opening, both colours
        if game % 2 == 0:
            results.append(play(args.a, args.b, opening, args.movetime))
        else:
            results.append(1 - play(args.b, args.a, opening, args.movetime))
        n = len(results)
        mean = sum(results) / n
        margin = 1.96 * math.sqrt(sum((r - mean) ** 2 for r in results) / n / n)
        print(f"game {n}: A +{results.count(1.0)} ={results.count(0.5)} -{results.count(0.0)}  "
              f"Elo {elo(mean):+.0f} (95% {elo(mean - margin):+.0f} to {elo(mean + margin):+.0f})")


if __name__ == "__main__":
    main()
