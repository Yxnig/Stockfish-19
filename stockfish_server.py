# In stockfish_server.py (adapt attribute names to your existing Engine / Flask app)
import os
import chess
from mate_classifier_hook import MateClassifierHook

MATE_HOOK = MateClassifierHook(
    weights_path=os.environ.get("MATE_MODEL_PATH"),
    cache_size=65536,
    order_threshold=0.35,
    ext_threshold=0.85,
    max_extensions_per_request=2,
)


def apply_syzygy_options(engine, tablebase_enabled: bool, syzygy_path: str | None) -> None:
    if not tablebase_enabled or not syzygy_path:
        return
    engine.configure_uci({
        "SyzygyPath": syzygy_path,
        "SyzygyProbeDepth": "1",
        "SyzygyProbeLimit": "6",
    })


def analyse_request(engine, payload: dict) -> dict:
    board = chess.Board(payload["fen"])
    for uci in payload.get("moves") or []:
        mv = chess.Move.from_uci(uci)
        if mv in board.legal_moves:
            board.push(mv)

    movetime_ms = int(payload.get("movetime", 1000))
    depth = int(payload.get("depth", 18))
    max_accuracy = bool(payload.get("max_accuracy", False))
    use_classifier = bool(payload.get("use_classifier", False)) and not max_accuracy
    allow_mate_ext = bool(payload.get("allow_mate_ext", False)) and not max_accuracy
    mate_plies = payload.get("mate_plies")
    searchmoves = list(payload.get("searchmoves") or [])

    MATE_HOOK.reset_stats()
    ext_used = 0

    if use_classifier and searchmoves:
        searchmoves = MATE_HOOK.order_moves(board, searchmoves, movetime_ms)

    # Pure Stockfish UCI search is the sole source of mate scores and bestmove
    result = engine.search_uci(
        board=board,
        depth=depth,
        movetime_ms=movetime_ms,
        searchmoves=searchmoves or None,
        multipv=1 if max_accuracy else int(payload.get("multipv", 1)),
    )

    if allow_mate_ext and result.get("mate") is not None:
        ext_plies, ext_used = MATE_HOOK.extension_plies(board, mate_plies, movetime_ms, ext_used)
        if ext_used > 0:
            extended = engine.search_uci(
                board=board,
                depth=depth + 1,
                movetime_ms=min(movetime_ms * 2, 10000),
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
    return result
