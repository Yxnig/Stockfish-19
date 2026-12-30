#!/usr/bin/env python3
"""Play MateHunter against strength-limited Stockfish and count checkmates before move 50."""
import argparse
import math
import os
import sys

import chess
import chess.engine
import chess.pgn

HERE = os.path.dirname(os.path.abspath(__file__))


def wilson(k, n, z=1.96):
    """95% confidence interval for a proportion."""
    p, d = k / n, 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0, mid - half), min(1, mid + half)


def play(bot, opp, bot_white, args, game_id):
    board = chess.Board()
    bot_limit = chess.engine.Limit(time=args.movetime)
    opp_limit = chess.engine.Limit(time=args.opp_movetime)
    while not board.is_game_over(claim_draw=True) and board.fullmove_number <= args.max_moves:
        ours = board.turn == bot_white
        engine, limit = (bot, bot_limit) if ours else (opp, opp_limit)
        board.push(engine.play(board, limit, game=game_id).move)
    return board


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stockfish", default=os.environ.get("STOCKFISH_PATH", "stockfish"))
    ap.add_argument("--games", type=int, default=20, help="per Elo level, colors alternate")
    ap.add_argument("--elo", type=int, nargs="+", default=[2800, 3000])
    ap.add_argument("--movetime", type=float, default=1.0, help="bot seconds per move")
    ap.add_argument("--opp-movetime", type=float, default=1.0)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--hash", type=int, default=128)
    ap.add_argument("--aggression", type=int, default=25, help="0 = plain Stockfish + book")
    ap.add_argument("--no-book", action="store_true")
    ap.add_argument("--max-moves", type=int, default=120, help="use 49 to save time")
    ap.add_argument("--pgn", default="games.pgn")
    args = ap.parse_args()

    for elo in args.elo:
        bot = chess.engine.SimpleEngine.popen_uci([sys.executable, os.path.join(HERE, "matehunter.py")])
        opp = chess.engine.SimpleEngine.popen_uci(args.stockfish)
        tally = {"win": 0, "draw": 0, "loss": 0, "unfinished": 0}
        fast_mates, mate_moves = 0, []
        try:
            bot.configure({"StockfishPath": args.stockfish, "Threads": args.threads, "Hash": args.hash,
                           "Aggression": args.aggression, "OwnBook": not args.no_book})
            opp.configure({"Threads": args.threads, "Hash": args.hash,
                           "UCI_LimitStrength": True, "UCI_Elo": elo})
            for g in range(args.games):
                bot_white = g % 2 == 0
                board = play(bot, opp, bot_white, args, (elo, g))
                outcome = board.outcome(claim_draw=True)
                if outcome is None:
                    result = "unfinished"
                elif outcome.winner is None:
                    result = "draw"
                else:
                    result = "win" if outcome.winner == bot_white else "loss"
                tally[result] += 1
                move_no = (len(board.move_stack) + 1) // 2
                if result == "win" and board.is_checkmate():
                    mate_moves.append(move_no)
                    fast_mates += move_no < 50
                print(f"Elo {elo} game {g + 1} ({'White' if bot_white else 'Black'}): "
                      f"{result} after {move_no} moves", flush=True)

                pgn = chess.pgn.Game.from_board(board)
                names = ["MateHunter", f"Stockfish {elo}"]
                pgn.headers["White"], pgn.headers["Black"] = names if bot_white else names[::-1]
                pgn.headers["Result"] = outcome.result() if outcome else "*"
                with open(args.pgn, "a") as f:
                    print(pgn, end="\n\n", file=f)
        finally:
            bot.quit()
            opp.quit()

        n = sum(tally.values())
        if n:
            lo, hi = wilson(fast_mates, n)
            print(f"\n== UCI_Elo {elo}, aggression {args.aggression}: {tally}")
            print(f"== checkmate before move 50: {fast_mates}/{n} = {fast_mates / n:.0%} "
                  f"(95% CI {lo:.0%}-{hi:.0%}); mates at moves {sorted(mate_moves)}\n", flush=True)


if __name__ == "__main__":
    main()
