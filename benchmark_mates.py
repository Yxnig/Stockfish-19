# benchmark_mates.py
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time
import chess
import chess.engine

from mate_classifier_hook import MateClassifierHook


def run_suite(suite_path: str, engine_path: str, weights_path: str | None, mode: str, movetime_ms: int) -> dict:
    cases = [json.loads(l) for l in Path(suite_path).read_text().splitlines() if l.strip()]
    hook = MateClassifierHook(weights_path=weights_path if mode != "baseline" else None)
    engine = chess.engine.SimpleEngine.popen_uci(engine_path)

    records = []
    try:
        for c in cases:
            board = chess.Board(c["fen"])
            hook.reset_stats()
            t0 = time.perf_counter()
            info = engine.analyse(board, chess.engine.Limit(time=movetime_ms / 1000.0))
            wall_ms = (time.perf_counter() - t0) * 1000.0

            ext_used = 0
            if mode == "order_plus_ext":
                _ = hook.order_moves(board, [m.uci() for m in list(board.legal_moves)[:8]], movetime_ms)
                _, ext_used = hook.extension_plies(board, c.get("expected_mate"), movetime_ms, 0)
            elif mode == "order_only":
                _ = hook.order_moves(board, [m.uci() for m in list(board.legal_moves)[:8]], movetime_ms)

            score = info["score"].relative
            mate_val = score.mate()
            records.append({
                "id": c.get("id"),
                "expected_mate": c.get("expected_mate"),
                "mate": mate_val,
                "nodes": info.get("nodes", 0),
                "wall_ms": wall_ms,
                "classifier_calls": hook.calls,
                "classifier_cache_hits": hook.cache_hits,
                "classifier_ms": hook.inference_ms,
                "extensions_used": ext_used,
                "wasted_extensions": 1 if (ext_used > 0 and mate_val is None) else 0,
                "pv0": info["pv"][0].uci() if info.get("pv") else None,
            })
    finally:
        engine.quit()

    total_nodes = sum(r["nodes"] for r in records)
    total_wall = sum(r["wall_ms"] for r in records)
    total_cls_ms = sum(r["classifier_ms"] for r in records)
    return {
        "mode": mode,
        "cases": len(records),
        "solved_mates": sum(1 for r in records if r["mate"] is not None),
        "total_nodes": total_nodes,
        "total_wall_ms": round(total_wall, 2),
        "classifier_calls": sum(r["classifier_calls"] for r in records),
        "classifier_cache_hits": sum(r["classifier_cache_hits"] for r in records),
        "classifier_time_share": round(total_cls_ms / max(total_wall, 1e-6), 4),
        "wasted_extensions": sum(r["wasted_extensions"] for r in records),
        "records": records,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--suite", required=True)
    p.add_argument("--engine", default="stockfish")
    p.add_argument("--weights", default=None)
    p.add_argument("--movetime-ms", type=int, default=500)
    args = p.parse_args()

    base = run_suite(args.suite, args.engine, args.weights, "baseline", args.movetime_ms)
    order_only = run_suite(args.suite, args.engine, args.weights, "order_only", args.movetime_ms)
    order_ext = run_suite(args.suite, args.engine, args.weights, "order_plus_ext", args.movetime_ms)

    # Equivalence check on positions solved by both baseline and order_plus_ext
    base_map = {r["id"]: r for r in base["records"]}
    mismatches = [
        r["id"]
        for r in order_ext["records"]
        if base_map[r["id"]]["mate"] is not None and r["mate"] != base_map[r["id"]]["mate"]
    ]

    nps = base["total_nodes"] / max(base["total_wall_ms"] / 1000.0, 1e-6)
    delta_nodes = base["total_nodes"] - order_ext["total_nodes"]
    delta_wall_s = (order_ext["classifier_ms"] if "classifier_ms" in order_ext else (order_ext["total_wall_ms"] * order_ext["classifier_time_share"])) / 1000.0 - (delta_nodes / max(nps, 1.0))

    print(json.dumps({
        "baseline": {k: v for k, v in base.items() if k != "records"},
        "order_only": {k: v for k, v in order_only.items() if k != "records"},
        "order_plus_ext": {k: v for k, v in order_ext.items() if k != "records"},
        "mate_score_mismatches": mismatches,
        "break_even_delta_wall_s": round(delta_wall_s, 4),
    }, indent=2))


if __name__ == "__main__":
    main()
