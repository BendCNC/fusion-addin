import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_export_geometry import EXPORTER as E  # noqa: E402


def candidate(x0, y0, x1, y1):
    return {"isStraight": True, "hinge_start_x_in": x0, "hinge_start_y_in": y0,
            "hinge_end_x_in": x1, "hinge_end_y_in": y1,
            "hingeSegments": [[{"x_in": x0, "y_in": y0}, {"x_in": x1, "y_in": y1}]]}


class HingeMergeOverlapTest(unittest.TestCase):
    def test_contained_collinear_span_is_same_hinge(self):
        # Diagonal line; second span lies inside the first (flat pattern reports it twice).
        r = E._merge_collinear_hinge_candidates([candidate(0, 10, 10, 0), candidate(3, 7, 5, 5)])
        self.assertTrue(r["hingeMergeQualified"])
        self.assertEqual(len(r["hingeSegments"]), 1)

    def test_partial_overlap_is_union(self):
        r = E._merge_collinear_hinge_candidates([candidate(0, 0, 6, 0), candidate(4, 0, 10, 0)])
        self.assertTrue(r["hingeMergeQualified"])
        seg = r["hingeSegments"]
        self.assertEqual(len(seg), 1)
        self.assertAlmostEqual(seg[0][1]["x_in"] - seg[0][0]["x_in"], 10)

    def test_disjoint_spans_stay_separate(self):
        r = E._merge_collinear_hinge_candidates([candidate(0, 0, 4, 0), candidate(6, 0, 10, 0)])
        self.assertTrue(r["hingeMergeQualified"])
        self.assertEqual(len(r["hingeSegments"]), 2)

    def test_diagonal_split_spans_stay_exactly_collinear(self):
        # 4-dp source points on a 50-degree line: merged spans must share one exact line.
        r = E._merge_collinear_hinge_candidates([candidate(-4.778, 6.0316, 0.2628, 12.0806),
                                                 candidate(7.452, 20.7076, 12.4928, 26.7567)])
        self.assertTrue(r["hingeMergeQualified"])
        s, t = r["hingeSegments"][0][0], r["hingeSegments"][-1][1]
        dx, dy = t["x_in"] - s["x_in"], t["y_in"] - s["y_in"]
        for seg in r["hingeSegments"]:
            for p in seg:
                off = ((p["x_in"] - s["x_in"]) * dy - (p["y_in"] - s["y_in"]) * dx) / (dx * dx + dy * dy) ** .5
                self.assertLess(abs(off), 1e-12)

    def test_non_collinear_still_rejected(self):
        r = E._merge_collinear_hinge_candidates([candidate(0, 0, 4, 0), candidate(6, 1, 10, 1)])
        self.assertFalse(r["hingeMergeQualified"])


if __name__ == "__main__":
    unittest.main()
