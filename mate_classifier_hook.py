# mate_classifier_hook.py
from __future__ import annotations

from collections import OrderedDict
import time
import chess
import numpy as np

from training_features import MATE_HORIZONS, extract_features


class MateClassifierHook:
    def __init__(
        self,
        weights_path: str | None = None,
        cache_size: int = 65536,
        order_threshold: float = 0.35,
        ext_threshold: float = 0.85,
        max_extensions_per_request: int = 2,
    ) -> None:
        self.cache: OrderedDict[str, dict[int, float]] = OrderedDict()
        self.cache_size = cache_size
        self.order_threshold = order_threshold
        self.ext_threshold = ext_threshold
        self.max_extensions_per_request = max_extensions_per_request
        self.enabled = False
        self.temperature = np.ones(len(MATE_HORIZONS), dtype=np.float32)
        self.calls = 0
        self.cache_hits = 0
        self.inference_ms = 0.0

        if weights_path:
            data = np.load(weights_path)
            self.w1, self.b1 = data["w1"], data["b1"]
            self.w2, self.b2 = data["w2"], data["b2"]
            self.w3, self.b3 = data["w3"], data["b3"]
            if "temperature" in data:
                self.temperature = data["temperature"].astype(np.float32)
            self.enabled = True

    def reset_stats(self) -> None:
        self.calls = 0
        self.cache_hits = 0
        self.inference_ms = 0.0

    @staticmethod
    def _cache_key(board: chess.Board) -> str:
        # Probabilities only (never mate scores); 4-field FEN key avoids castling/EP stale hits
        return " ".join(board.fen().split(" ")[:4])

    @staticmethod
    def passes_prefilter(board: chess.Board, movetime_ms: int, mate_plies: int | None) -> bool:
        if movetime_ms < 150:
            return False
        if mate_plies is not None or board.is_check() or len(board.piece_map()) <= 7:
            return True
        return any(board.gives_check(m) for m in board.legal_moves)

    def predict(self, board: chess.Board, movetime_ms: int, mate_plies: int | None) -> dict[int, float]:
        zeros = {h: 0.0 for h in MATE_HORIZONS}
        if not self.enabled or not self.passes_prefilter(board, movetime_ms, mate_plies):
            return zeros

        key = self._cache_key(board)
        hit = self.cache.get(key)
        if hit is not None:
            self.cache.move_to_end(key)
            self.cache_hits += 1
            return hit

        t0 = time.perf_counter()
        x = extract_features(board)
        h1 = np.maximum(0.0, x @ self.w1 + self.b1)
        h2 = np.maximum(0.0, h1 @ self.w2 + self.b2)
        logits = (h2 @ self.w3 + self.b3) / np.maximum(self.temperature, 1e-3)
        probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -30.0, 30.0)))
        self.inference_ms += (time.perf_counter() - t0) * 1000.0
        self.calls += 1

        out = {h: float(probs[i]) for i, h in enumerate(MATE_HORIZONS)}
        self.cache[key] = out
        if len(self.cache) > self.cache_size:
            self.cache.popitem(last=False)
        return out

    def order_moves(self, board: chess.Board, moves: list[str], movetime_ms: int) -> list[str]:
        if not self.enabled or len(moves) <= 1:
            return moves
        scored: list[tuple[float, str]] = []
        for uci in moves:
            mv = chess.Move.from_uci(uci)
            if mv not in board.legal_moves:
                continue
            prio = (2.0 if board.gives_check(mv) else 0.0) + (1.0 if board.is_capture(mv) else 0.0)
            board.push(mv)
            probs = self.predict(board, movetime_ms=movetime_ms, mate_plies=6)
            board.pop()
            if probs and max(probs.values()) >= self.order_threshold:
                prio += 3.0 * (
                    0.5 * probs.get(4, 0.0)
                    + 0.35 * probs.get(6, 0.0)
                    + 0.15 * probs.get(10, 0.0)
                )
            scored.append((prio, uci))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [uci for _, uci in scored]

    def extension_plies(
        self,
        board: chess.Board,
        mate_plies: int | None,
        movetime_ms: int,
        used: int,
    ) -> tuple[int, int]:
        if not self.enabled or mate_plies is None or used >= self.max_extensions_per_request:
            return mate_plies or 0, used
        probs = self.predict(board, movetime_ms=movetime_ms, mate_plies=mate_plies)
        target_h = min(MATE_HORIZONS, key=lambda h: abs(h - mate_plies))
        if probs.get(target_h, 0.0) >= self.ext_threshold:
            return min(100, mate_plies + 1), used + 1
        return mate_plies, used
