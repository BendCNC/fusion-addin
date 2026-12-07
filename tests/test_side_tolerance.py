import unittest

from test_export_geometry import EXPORTER as BendCNC


class SideToleranceTests(unittest.TestCase):
    def test_reads_press_setting_and_clamps_to_075(self):
        self.assertAlmostEqual(BendCNC.press_side_tolerance_mm('{"punchCoverageSideToleranceIn": 0.6}'), 15.24)
        self.assertAlmostEqual(BendCNC.press_side_tolerance_mm('{"punchCoverageSideToleranceIn": 2}'), 19.05)
        self.assertAlmostEqual(BendCNC.press_side_tolerance_mm(None), 13.97)
        self.assertAlmostEqual(BendCNC.press_side_tolerance_mm('{}'), 13.97)
        self.assertAlmostEqual(BendCNC.press_side_tolerance_mm('{"punchCoverageSideToleranceIn": -1}'), 13.97)

    def test_reads_press_upper_finger_distance(self):
        self.assertAlmostEqual(BendCNC.press_upper_finger_min_flange_mm('{"upperFingerMinFlangeIn": 2}'), 50.8)
        self.assertAlmostEqual(BendCNC.press_upper_finger_min_flange_mm('{"upperFingerMinFlangeIn": 99}'), 1016.0)
        self.assertEqual(BendCNC.press_upper_finger_min_flange_mm('{}'), 0.0)
        self.assertEqual(BendCNC.press_upper_finger_min_flange_mm(None), 0.0)

    def test_warns_only_above_half_inch(self):
        plan = {"stages": [
            {"bendId": "1", "toolSupport": {"byKind": {"punch": {"leftMm": 12.7, "rightMm": 0}}}},
            {"bendId": "5", "toolSupport": {"byKind": {"punch": {"leftMm": 13.15, "rightMm": 13.15}}}},
        ]}
        lines = BendCNC.side_tolerance_warnings(plan)
        self.assertEqual(len(lines), 1)
        self.assertIn("stroke 2 (B5)", lines[0])
        self.assertIn("0.518 in", lines[0])


if __name__ == "__main__":
    unittest.main()


def test_local_settings_cache_used_when_press_unreachable(tmp_path):
    cache = str(tmp_path / "c.json")
    assert BendCNC.press_local_settings_text(None, cache) is None
    text = '{"punchCoverageSideToleranceIn": 0.55}'
    assert BendCNC.press_local_settings_text(text, cache) == text
    assert abs(BendCNC.press_side_tolerance_mm(BendCNC.press_local_settings_text(None, cache)) - 13.97) < 1e-9
