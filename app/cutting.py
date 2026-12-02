"""合批下料排料求解（纯 Python，不依赖 Flask / SQLite）。

业务模型
--------
几张领用单可以合在一起下料：每件的**坯长**取领用单尺寸快照上限，
向上取整到整毫米；同规格原料（定长）每切一件再扣一道**锯缝**。
目标是在「能切齐」的前提下使**用料根数最少**，并逐根给出要切的
单号、坯长与剩余长度；排不下则判定缺料。

求解方法
--------
单批最多 12 件，是一维装箱（bin packing）小规模实例。这里用
「按理论下界逐根增加 + 回溯试装」精确求解最小根数：

- 每件占用长度 = 坯长 + 锯缝；
- 下界 LB = ceil(总占用 / 原料长度)；
- 从 k = LB 开始尝试把全部件装入 k 根原料（降序首次适配 + 回溯，
  利用「相同余量不重复试」「恰好装满即定」两条剪枝），第一组可行
  的 k 即最少根数；k 超过可用根数即缺料。

输入相同时输出完全确定（排序规则固定），便于「同一方案重复确认」
的幂等比对与测试。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

#: 浮点容差（mm）。
EPS = 1e-9
#: 单批最多合切件数。
MAX_BATCH_PIECES = 12


@dataclass(frozen=True)
class CutPiece:
    """一件待切坯料。"""

    order_no: str
    blank_len_mm: int


def blank_len_of(high_mm: float) -> int:
    """坯长：领用单尺寸上限向上取整到整毫米。"""
    return int(math.ceil(float(high_mm) - EPS))


def _mm(value: float) -> float:
    return round(float(value), 3)


def _pack_into_k(sizes_desc: list[float], capacity: float, k: int) -> list[list[int]] | None:
    """尝试把（已降序的）件装入至多 k 根原料。

    返回每根原料所装件的下标列表（相对 ``sizes_desc``），装不下返回 None。
    回溯 + 两条经典剪枝：相同余量的原料只试一次；恰好装满则不再尝试其它根。
    """
    n = len(sizes_desc)
    remaining: list[float] = []
    assignment: list[list[int]] = []

    def backtrack(pos: int) -> bool:
        if pos == n:
            return True
        size = sizes_desc[pos]
        tried: set[float] = set()
        for b in range(len(remaining)):
            rem = remaining[b]
            if size > rem + EPS:
                continue
            key = round(rem, 6)
            if key in tried:
                continue
            tried.add(key)
            remaining[b] = rem - size
            assignment[b].append(pos)
            if backtrack(pos + 1):
                return True
            assignment[b].pop()
            remaining[b] = rem
            if abs(rem - size) <= EPS:
                # 恰好装满仍走不通：该件放其它根只会更差，剪枝。
                return False
        if len(remaining) < k:
            remaining.append(capacity - size)
            assignment.append([pos])
            if backtrack(pos + 1):
                return True
            assignment.pop()
            remaining.pop()
        return False

    return assignment if backtrack(0) else None


def solve_cutting(
    pieces: list[CutPiece],
    stock_len_mm: float,
    stock_count: int,
    kerf_mm: float,
) -> dict[str, Any]:
    """求用料根数最少的排法。

    :return: ``ok=True`` 时含 ``stocks``（逐根：单号/坯长/剩余长度）；
             ``ok=False`` 时含缺料说明 ``reason`` 与最少需要根数。
    """
    n = len(pieces)
    if n == 0:
        return {"ok": False, "reason": "本批没有要切的件", "total_pieces": 0}

    stock_len = float(stock_len_mm)
    kerf = float(kerf_mm)

    oversized = [p for p in pieces if p.blank_len_mm + kerf > stock_len + EPS]
    if oversized:
        sample = oversized[0]
        return {
            "ok": False,
            "reason": (
                f"缺料：单号 {sample.order_no} 的坯长 {sample.blank_len_mm} mm "
                f"加锯缝 {_mm(kerf)} mm 已超过原料长度 {_mm(stock_len)} mm，单件即排不下"
            ),
            "total_pieces": n,
            "stock_count": int(stock_count),
        }

    sizes = [p.blank_len_mm + kerf for p in pieces]
    # 固定排序：坯长降序，同长按单号，保证同输入必同排法。
    order = sorted(range(n), key=lambda i: (-pieces[i].blank_len_mm, pieces[i].order_no, i))
    sorted_sizes = [sizes[i] for i in order]

    total = sum(sorted_sizes)
    lower_bound = max(1, math.ceil((total - EPS) / stock_len))
    best: list[list[int]] | None = None
    used_k = lower_bound
    for k in range(lower_bound, n + 1):
        best = _pack_into_k(sorted_sizes, stock_len, k)
        if best is not None:
            used_k = k
            break
    if best is None:  # 理论上 n 根必可装（已排除单件超长），防御性返回。
        best = [[i] for i in range(n)]
        used_k = n

    if used_k > int(stock_count):
        return {
            "ok": False,
            "reason": (
                f"缺料：本批共 {n} 件，最少需要 {used_k} 根原料，"
                f"当前可用只有 {int(stock_count)} 根；请减少本批件数或补充原料"
            ),
            "needed_stocks": used_k,
            "stock_count": int(stock_count),
            "total_pieces": n,
        }

    stocks: list[dict[str, Any]] = []
    for seq, bin_positions in enumerate(best, start=1):
        stock_pieces = [pieces[order[pos]] for pos in bin_positions]
        used = sum(p.blank_len_mm + kerf for p in stock_pieces)
        stocks.append(
            {
                "seq": seq,
                "pieces": [
                    {"order_no": p.order_no, "blank_len_mm": p.blank_len_mm}
                    for p in stock_pieces
                ],
                "used_mm": _mm(used),
                "remainder_mm": _mm(stock_len - used),
            }
        )

    return {
        "ok": True,
        "stocks": stocks,
        "stocks_used": used_k,
        "stock_count": int(stock_count),
        "total_pieces": n,
        "stock_len_mm": _mm(stock_len),
        "kerf_mm": _mm(kerf),
    }
