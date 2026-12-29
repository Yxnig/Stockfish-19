# stockfish_server.py
from __future__ import annotations

import os
import threading
from typing import Any

import chess
import chess.engine
from flask import Flask, jsonify, request

from mate_classifier_hook import MateClassifierHook

app = Flask(__name__)

ENGINE_LOCK = threading.Lock()
STOCKFISH_BIN = os.environ.get("STOCKFISH_BIN", "stockfish")
SYZYGY_PATH = os.environ.get("SYZYGY_PATH")

MATE_HOOK = MateClassifierHook(
    weights_path=os.environ.get("MATE_MODEL_PATH"),
    cache_size=65536,
    order_threshold=0.35,
    ext_threshold=0.85,
    max_extensions_per_request=2,
)

_engine: chess.engine.SimpleEngine | None = None


def get_engine() -> chess.engine.SimpleEngine:
    global _engine
    if _engine is None:
        eng = chess.engine.SimpleEngine.popen_uci(STOCKFISH_BIN)
        options: dict[str, Any] = {}
        if SYZYGY_PATH:
            options["SyzygyPath"] = SYZYGY_PATH
            options["SyzygyProbeDepth"] = "1"
            options["SyzygyProbeLimit"] = "6"
        if options:
            eng.configure(options)
        _engine = eng
    return _engine


def build_board(payload: dict[str, Any]) -> chess.Board:
    fen = payload.get("fen")
    board = chess.Board(fen) if fen else chess.Board()
    moves = payload.get("moves") or []
    # Only replay moves when fen is omitted/startpos or caller explicitly asks
    if not fen or payload.get("replay_moves_on_fen") is True:
        for uci in moves:
            mv = chess.Move.from_uci(uci)
            if mv not in board.legal_moves:
                break
            board.push(mv)
    return board


def run_search(
    board: chess.Board,
    depth: int,
    movetime_ms: int,
    searchmoves: list[chess.Move] | None,
    multipv: int,
) -> dict[str, Any]:
    limit = chess.engine.Limit(
        depth=max(1, depth),
        time=max(0.05, movetime_ms / 1000.0),
    )
    with ENGINE_LOCK:
        eng = get_engine()
        info = eng.analyse(
            board,
            limit,
            root_moves=searchmoves or None,
            multipv=max(1, multipv),
        )

    entries = info if isinstance(info, list) else [info]
    top = entries[0]
    pv = top.get("pv") or []
    bestmove = pv[0].uci() if pv else None

    score = top.get("score")
    rel = score.relative if score is not None else None
    mate_val = rel.mate() if rel is not None else None
    cp_val = rel.score(mate_score=100000) if rel is not None else None

    legal_count = board.legal_moves.count()
    stalemate_played = bool(board.is_stalemate() or (legal_count == 0 and not board.is_check()))

    return {
        "bestmove": bestmove,
        "eval": cp_val,
        "mate": mate_val,
        "sacrifice": False,
        "stalemate_played": stalemate_played,
        "nodes": int(top.get("nodes", 0)),
        "tbhits": int(top.get("tbhits", 0)),
    }


@app.post("/analyse")
def analyse() -> Any:
    payload = request.get_json(force=True, silent=True) or {}
    board = build_board(payload)

    movetime_ms = int(payload.get("movetime", 1000))
    depth = int(payload.get("depth", 18))
    max_accuracy = bool(payload.get("max_accuracy", False))
    use_classifier = bool(payload.get("use_classifier", False)) and not max_accuracy
    allow_mate_ext = bool(payload.get("allow_mate_ext", False)) and not max_accuracy
    mate_plies = payload.get("mate_plies")

    raw_searchmoves = list(payload.get("searchmoves") or [])
    if use_classifier and raw_searchmoves:
        raw_searchmoves = MATE_HOOK.order_moves(board, raw_searchmoves, movetime_ms)

    searchmoves = [
        chess.Move.from_uci(u)
        for u in raw_searchmoves
        if chess.Move.from_uci(u) in board.legal_moves
    ]

    MATE_HOOK.reset_stats()
    ext_used = 0
    multipv = 1 if max_accuracy else int(payload.get("multipv", 1))

    result = run_search(board, depth, movetime_ms, searchmoves or None, multipv)

    if allow_mate_ext and result.get("mate") is not None:
        _, ext_used = MATE_HOOK.extension_plies(board, mate_plies, movetime_ms, ext_used)
        if ext_used > 0:
            extended = run_search(
                board=board,
                depth=depth + 1,
                movetime_ms=min(movetime_ms * 2, 5000),
                searchmoves=searchmoves or None,
                multipv=1,
            )
            if extended.get("mate") is not None:
                result = extended

    wasted_extensions = 1 if (ext_used > 0 and result.get("mate") is None) else 0
    result["classifier_calls"] = MATE_HOOK.calls
    result["classifier_cache_hits"] = MATE_HOOK.cache_hits
    result["classifier_ms"] = round(MATE_HOOK.inference_ms, 3)
    result["extensions_used"] = ext_used
    result["wasted_extensions"] = wasted_extensions
    return jsonify(result)


@app.get("/health")
def health() -> Any:
    return jsonify({"status": "ok", "engine": STOCKFISH_BIN, "classifier": MATE_HOOK.enabled})
