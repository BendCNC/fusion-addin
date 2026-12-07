import unittest

from test_export_geometry import EXPORTER as E


class PointOnShortSegmentTest(unittest.TestCase):
    def test_short_relief_chord_does_not_claim_distant_point(self):
        # Corner-relief arc chord 0.006 in long; the bend chord across the relief
        # passes 0.0104 in below it and must not count as material boundary.
        start, end = E._make_point(-0.9918, 0.9738), E._make_point(-0.9858, 0.9738)
        self.assertFalse(E._v5_point_on_segment(E._make_point(-0.98885, 0.9634), start, end))
        self.assertTrue(E._v5_point_on_segment(E._make_point(-0.9888, 0.97385), start, end))


if __name__ == "__main__":
    unittest.main()
