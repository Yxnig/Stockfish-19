# training_features.py
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import chess
import chess.syzygy
import numpy as np
from sklearn.neural_network import MLPClassifier

MATE_HORIZONS = (2, 4, 6, 10)
PIECE_TYPES = (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN)
FEATURE_DIM = 33


def extract_features(board: chess.Board) -> np.ndarray:
    feats: list[float] = []
    us = board.turn
    them = not us
    enemy_king = board.king(them)
    my_king = board.king(us)

    # 10 material + imbalance features
    for pt in PIECE_TYPES:
        my_c = len(board.pieces(pt, us))
        op_c = len(board.pieces(pt, them))
        feats.extend([float(my_c), float(my_c - op_c)])

    # 7 game-state features
    feats.extend([
        1.0 if us == chess.WHITE else 0.0,
        float(board.has_kingside_castling_rights(us)),
        float(board.has_queenside_castling_rights(us)),
        float(board.has_kingside_castling_rights(them)),
        float(board.has_queenside_castling_rights(them)),
        1.0 if board.ep_square is not None else 0.0,
        min(board.halfmove_clock / 100.0, 1.0),
    ])

    # 5 tactical / mobility features
    legal = list(board.legal_moves)
    checks = sum(1 for m in legal if board.gives_check(m))
    captures = sum(1 for m in legal if board.is_capture(m))
    promotions = sum(1 for m in legal if m.promotion is not None)
    feats.extend([
        float(checks),
        float(captures),
        float(promotions),
        float(len(legal)) / 60.0,
        1.0 if board.is_check() else 0.0,
    ])

    # 11 king-safety & tropism features
    if enemy_king is not None:
        ring = chess.SquareSet(chess.BB_KING_ATTACKS[enemy_king])
        my_ring_att = sum(1 for sq in ring if board.is_attacked_by(us, sq))
        op_ring_def = sum(1 for sq in ring if board.is_attacked_by(them, sq))
        ek_f, ek_r = chess.square_file(enemy_king), chess.square_rank(enemy_king)

        dists = []
        for pt in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
            sqs = board.pieces(pt, us)
            if sqs:
                d = min(
                    abs(chess.square_file(s) - ek_f) + abs(chess.square_rank(s) - ek_r)
                    for s in sqs
                )
                dists.append(d / 14.0)
            else:
                dists.append(1.0)

        shield = 0
        for df in (-1, 0, 1):
            f = ek_f + df
            r = ek_r + (1 if them == chess.WHITE else -1)
            if 0 <= f < 8 and 0 <= r < 8:
                p = board.piece_at(chess.square(f, r))
                if p and p.piece_type == chess.PAWN and p.color == them:
                    shield += 1

        own_king_att = (
            sum(
                1
                for sq in chess.SquareSet(chess.BB_KING_ATTACKS[my_king])
                if board.is_attacked_by(them, sq)
            )
            if my_king is not None
            else 0.0
        )

        feats.extend([
            float(my_ring_att) / 8.0,
            float(op_ring_def) / 8.0,
            float(len(ring)) / 8.0,
            *dists,
            float(shield) / 3.0,
            float(own_king_att) / 8.0,
            float(len(board.piece_map())) / 32.0,
        ])
    else:
        feats.extend([0.0] * 11)

    arr = np.asarray(feats, dtype=np.float32)
    assert arr.shape == (FEATURE_DIM,)
    return arr


def group_key_for_board(board: chess.Board, group_id: str | None = None) -> str:
    if group_id:
        return f"grp:{group_id}"
    epd_core = board.epd(en_passant="-").split(" ")[0]
    mat_sig = "".join(
        f"{chess.piece_symbol(pt)}{len(board.pieces(pt, chess.WHITE))}-{len(board.pieces(pt, chess.BLACK))}"
        for pt in PIECE_TYPES
    )
    return hashlib.sha1(f"{epd_core}|{mat_sig}|{int(board.turn)}".encode()).hexdigest()[:16]


def labels_from_mate_moves(mate_moves: int | None) -> list[float]:
    if mate_moves is None or mate_moves <= 0:
        return [0.0 for _ in MATE_HORIZONS]
    return [1.0 if mate_moves <= h else 0.0 for h in MATE_HORIZONS]


def build_syzygy_rows(
    fens: list[str],
    syzygy_dir: str,
    limit: int = 50000,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with chess.syzygy.open_tablebase(syzygy_dir) as tb:
        for fen in fens[:limit]:
            board = chess.Board(fen)
            if len(board.piece_map()) > 7 or board.castling_rights:
                continue
            wdl = tb.get_wdl(board)
            dtz = tb.get_dtz(board)
            if wdl is None:
                continue
            # WDL==2 is unconditional win under 50-move rule; approximate move horizon from DTZ only as weak signal
            mate_moves: int | None = None
            if wdl == 2 and dtz is not None and dtz > 0:
                mate_moves = max(1, (dtz + 1) // 2)
            rows.append({
                "fen": board.fen(),
                "group": group_key_for_board(board, f"tb:{board.epd().split(' ')[1]}"),
                "labels": labels_from_mate_moves(mate_moves),
                "source": "syzygy",
            })
    return rows


def fit_temperature(logits: np.ndarray, targets: np.ndarray) -> np.ndarray:
    temps = np.ones(logits.shape[1], dtype=np.float32)
    grid = np.linspace(0.25, 4.0, 76)
    eps = 1e-7
    for j in range(logits.shape[1]):
        best_t, best_nll = 1.0, float("inf")
        y, z = targets[:, j], logits[:, j]
        for t in grid:
            p = np.clip(1.0 / (1.0 + np.exp(-np.clip(z / t, -30.0, 30.0))), eps, 1.0 - eps)
            nll = -np.mean(y * np.log(p) + (1.0 - y) * np.log(1.0 - p))
            if nll < best_nll:
                best_nll, best_t = nll, float(t)
        temps[j] = best_t
    return temps


def train_and_export(dataset_jsonl: str, out_npz: str, seed: int = 42) -> dict[str, float]:
    rows = [json.loads(line) for line in Path(dataset_jsonl).read_text().splitlines() if line.strip()]
    rng = np.random.default_rng(seed)
    groups = sorted({r["group"] for r in rows})
    rng.shuffle(groups)
    n = len(groups)
    tr_g = set(groups[: int(0.8 * n)])
    va_g = set(groups[int(0.8 * n) : int(0.9 * n)])

    def pack(pred):
        sub = [r for r in rows if pred(r["group"])]
        X = np.vstack([extract_features(chess.Board(r["fen"])) for r in sub]).astype(np.float32)
        Y = np.asarray([r["labels"] for r in sub], dtype=np.float32)
        return X, Y

    X_tr, Y_tr = pack(lambda g: g in tr_g)
    X_va, Y_va = pack(lambda g: g in va_g)
    X_te, Y_te = pack(lambda g: g not in tr_g and g not in va_g)

    clf = MLPClassifier(
        hidden_layer_sizes=(128, 64),
        activation="relu",
        alpha=1e-4,
        max_iter=40,
        early_stopping=True,
        random_state=seed,
    )
    clf.fit(X_tr, Y_tr)

    def logits_of(X: np.ndarray) -> np.ndarray:
        h = X
        for w, b in zip(clf.coefs_[:-1], clf.intercepts_[:-1]):
            h = np.maximum(0.0, h @ w + b)
        return h @ clf.coefs_[-1] + clf.intercepts_[-1]

    temps = fit_temperature(logits_of(X_va), Y_va)
    test_probs = 1.0 / (1.0 + np.exp(-np.clip(logits_of(X_te) / temps, -30.0, 30.0)))
    brier = float(np.mean((test_probs - Y_te) ** 2))

    np.savez(
        out_npz,
        w1=clf.coefs_[0].astype(np.float32),
        b1=clf.intercepts_[0].astype(np.float32),
        w2=clf.coefs_[1].astype(np.float32),
        b2=clf.intercepts_[1].astype(np.float32),
        w3=clf.coefs_[2].astype(np.float32),
        b3=clf.intercepts_[2].astype(np.float32),
        temperature=temps.astype(np.float32),
        test_brier=np.asarray([brier], dtype=np.float32),
    )
    return {"train_rows": float(len(X_tr)), "val_rows": float(len(X_va)), "test_rows": float(len(X_te)), "test_brier": brier}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    metrics = train_and_export(args.dataset, args.out, seed=args.seed)
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
