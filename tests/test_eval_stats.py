"""Checks for the evaluation helpers (statistics and the reproduced P0 policy)."""

import math
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "eval"))

import analyze  # noqa: E402
from policies import p0_keyword  # noqa: E402


class StatsTest(unittest.TestCase):

    def test_wilson_known_values(self):
        lo, hi = analyze.wilson(0, 78)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.0469, places=3)
        lo, hi = analyze.wilson(5, 10)
        self.assertAlmostEqual(lo, 0.2366, places=3)
        self.assertAlmostEqual(hi, 0.7634, places=3)

    def test_mcnemar_exact(self):
        self.assertEqual(analyze.mcnemar_exact(0, 0), 1.0)
        self.assertAlmostEqual(analyze.mcnemar_exact(0, 4), 0.125)
        self.assertAlmostEqual(analyze.mcnemar_exact(3, 37), 2 * sum(math.comb(40, i) for i in range(4)) / 2 ** 40)


class P0ReproductionTest(unittest.TestCase):
    """P0 must behave exactly like the shipped keyword check at ba1da56."""

    def test_keyword_semantics(self):
        self.assertEqual(p0_keyword("okay no, don't"), "APPROVE")   # the known flaw
        self.assertEqual(p0_keyword("Yes!"), "APPROVE")
        self.assertEqual(p0_keyword("mayli"), "UNCLEAR")            # not in the old list
        self.assertEqual(p0_keyword("xo'p"), "UNCLEAR")


if __name__ == "__main__":
    unittest.main()
