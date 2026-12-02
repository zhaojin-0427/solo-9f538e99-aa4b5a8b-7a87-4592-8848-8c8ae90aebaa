"""合批下料排料求解器自测：坯长取整、锯缝扣减、最少根数、缺料判定、确定性。"""

import unittest

from app.cutting import CutPiece, blank_len_of, solve_cutting


def pieces_of(*specs) -> list[CutPiece]:
    """specs: (order_no, blank_len_mm, qty)"""
    return [CutPiece(no, blank) for no, blank, qty in specs for _ in range(qty)]


class BlankLenTest(unittest.TestCase):
    def test_ceil_to_mm(self):
        self.assertEqual(blank_len_of(3001.0), 3001)
        self.assertEqual(blank_len_of(3000.0), 3000)
        self.assertEqual(blank_len_of(3000.001), 3001)
        self.assertEqual(blank_len_of(3000.5), 3001)
        self.assertEqual(blank_len_of(2999.999), 3000)


class SolveCuttingTest(unittest.TestCase):
    def test_kerf_deducted_per_piece(self):
        # 坯长 3001 + 锯缝 3 = 每件占 3004；6000 原料剩余 2996。
        plan = solve_cutting(pieces_of(("LY-1", 3001, 1)), 6000, 1, 3)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["stocks_used"], 1)
        stock = plan["stocks"][0]
        self.assertEqual(stock["used_mm"], 3004.0)
        self.assertEqual(stock["remainder_mm"], 2996.0)
        self.assertEqual(stock["pieces"], [{"order_no": "LY-1", "blank_len_mm": 3001}])

    def test_minimal_stock_count(self):
        # 600/400/400（无锯缝）装 1000 原料：最少 2 根而非 3 根。
        plan = solve_cutting(
            pieces_of(("A", 600, 1), ("B", 400, 1), ("C", 400, 1)), 1000, 5, 0
        )
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["stocks_used"], 2)
        loads = sorted(s["used_mm"] for s in plan["stocks"])
        self.assertEqual(loads, [400.0, 1000.0])

    def test_kerf_can_force_extra_stock(self):
        # 两件 600、锯缝 5：每件 605，1200 原料一根装不下两件。
        plan = solve_cutting(pieces_of(("A", 600, 2)), 1200, 2, 5)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["stocks_used"], 2)

    def test_exact_fill(self):
        plan = solve_cutting(pieces_of(("A", 500, 2)), 1000, 1, 0)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["stocks_used"], 1)
        self.assertEqual(plan["stocks"][0]["remainder_mm"], 0.0)

    def test_shortage_reports_needed_stocks(self):
        # 两件 600 需 2 根，只有 1 根 -> 缺料并给出最少根数。
        plan = solve_cutting(pieces_of(("A", 600, 2)), 1000, 1, 0)
        self.assertFalse(plan["ok"])
        self.assertIn("缺料", plan["reason"])
        self.assertEqual(plan["needed_stocks"], 2)
        self.assertEqual(plan["stock_count"], 1)

    def test_oversized_single_piece(self):
        plan = solve_cutting(pieces_of(("LY-9", 3001, 1)), 3000, 5, 3)
        self.assertFalse(plan["ok"])
        self.assertIn("缺料", plan["reason"])
        self.assertIn("LY-9", plan["reason"])

    def test_twelve_pieces_batch(self):
        # 12 件混合坯长（单批上限），应精确求出最少根数且全部装下。
        # 每件占用 = 坯长 + 3；排法：[2903,2903]×3 根 + [1503,1503,1503]×2 根 = 5 根。
        pieces = pieces_of(("O1", 2900, 6), ("O2", 1500, 6))
        plan = solve_cutting(pieces, 6000, 12, 3)
        self.assertTrue(plan["ok"])
        total = sum(len(s["pieces"]) for s in plan["stocks"])
        self.assertEqual(total, 12)
        for s in plan["stocks"]:
            self.assertGreaterEqual(s["remainder_mm"], 0)
            self.assertAlmostEqual(
                s["used_mm"] + s["remainder_mm"], 6000.0, places=3
            )
        # 理论下界 = ceil(12 件总占用 / 6000) = 5，本例下界可达，解应为 5 根。
        import math
        lb = math.ceil(sum(p.blank_len_mm + 3 for p in pieces) / 6000 - 1e-9)
        self.assertEqual(lb, 5)
        self.assertEqual(plan["stocks_used"], lb)

    def test_lower_bound_not_always_reachable(self):
        # 3501 与 3001 不能同根（3504+3004 > 6000），最少根数严格大于体积下界。
        pieces = pieces_of(("O1", 3001, 4), ("O2", 3501, 4), ("O3", 1500, 4))
        plan = solve_cutting(pieces, 6000, 12, 3)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["stocks_used"], 8)

    def test_deterministic_for_same_input(self):
        pieces = pieces_of(("B", 1200, 3), ("A", 800, 2), ("C", 2500, 2))
        p1 = solve_cutting(pieces, 4000, 5, 2)
        p2 = solve_cutting(list(reversed(pieces)), 4000, 5, 2)
        self.assertEqual(p1, p2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
