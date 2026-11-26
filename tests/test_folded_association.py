"""Bend line <-> folded cylinder association (DP Bracket Rev D v2 regression)."""

import json
import os
import unittest

from test_export_geometry import EXPORTER

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DP_BRACKET = os.path.join(ROOT, "assets", "bcbends", "DP Bracket.bend")


def cyl(angle, length, areas, radius=0.1):
    return {"angle_deg": angle, "turn_deg": 180.0 - angle, "length_in": length,
            "radius_in": radius, "adjacentAreas_in2": sorted(areas), "featureOrder": 0}


# Flat panel areas of DP Bracket: ROOT 2.087, A 0.706, B 2.41 - hole, C 0.637.
FLAT = {"1": [0.706, 2.087], "3": [0.706, 2.30], "2": [0.637, 2.30]}
# Cylinders listed in an order that the old length-only grouping got wrong.
CYLS = [cyl(90.0, 1.0, [0.71, 2.29]), cyl(107.0, 1.1158, [0.64, 2.31]), cyl(141.0, 0.9988, [0.70, 2.08])]


def bends():
    return [{"id": 1, "length_in": 0.9988, "angle_deg": 90.0, "chainDepth": 0, "sequenceHint": 1},
            {"id": 2, "length_in": 1.1158, "angle_deg": 107.0, "chainDepth": 0, "sequenceHint": 2},
            {"id": 3, "length_in": 1.0, "angle_deg": 141.0, "chainDepth": 1, "sequenceHint": 3}]


class FoldedAssociationTests(unittest.TestCase):
    def test_dp_bracket_panel_areas_resolve_near_equal_lengths(self):
        out = {b["id"]: b for b in EXPORTER._associate_folded_measurements(bends(), CYLS, FLAT)}
        self.assertEqual(out[1]["angle_deg"], 141.0)
        self.assertEqual(out[1]["flatPatternAngle_deg"], 90.0)
        self.assertEqual(out[2]["angle_deg"], 107.0)
        self.assertEqual(out[3]["angle_deg"], 90.0)

    def test_order_of_inputs_does_not_change_mapping(self):
        out = {b["id"]: b["angle_deg"] for b in
               EXPORTER._associate_folded_measurements(list(reversed(bends())), list(reversed(CYLS)), FLAT)}
        self.assertEqual(out, {1: 141.0, 2: 107.0, 3: 90.0})

    def test_ambiguous_without_areas_keeps_flat_angle_and_reports(self):
        out = {b["id"]: b for b in EXPORTER._associate_folded_measurements(bends(), CYLS)}
        self.assertEqual(out[2]["angle_deg"], 107.0)
        for bend_id, flat in ((1, 90.0), (3, 141.0)):
            self.assertEqual(out[bend_id]["angle_deg"], flat)
            self.assertEqual(out[bend_id]["angleSource"], "flatPattern(ambiguousFolded)")
            self.assertIn("foldedAmbiguity", out[bend_id])

    def test_measurement_used_once(self):
        two = [{"id": 1, "length_in": 1.0, "angle_deg": 90.0}, {"id": 2, "length_in": 1.0, "angle_deg": 90.0}]
        out = EXPORTER._associate_folded_measurements(two, [cyl(141.0, 1.0, [1, 2])])
        self.assertEqual(sorted(b["angleSource"] for b in out), ["flatPattern(ambiguousFolded)"] * 2)

    def test_split_hinge_bend_matches_per_span_cylinder(self):
        # DCU Board Mount B7/B8: 2 spans of 1.09 in (material sum 2.18 in) at 160 deg.
        split = [{"id": 7, "length_in": 2.18, "angle_deg": 90.0, "radius_in": 0.08},
                 {"id": 3, "length_in": 4.0, "angle_deg": 90.0, "radius_in": 0.105}]
        cyls = [cyl(160.0, 1.09, [1, 2], 0.105), cyl(160.0, 1.09, [3, 4], 0.105), cyl(90.0, 4.0, [5, 6], 0.105)]
        out = {b["id"]: b for b in EXPORTER._associate_folded_measurements(split, cyls, None, {"7": 2, "3": 1})}
        self.assertEqual(out[7]["angle_deg"], 160.0)
        self.assertEqual(out[7]["radius_in"], 0.105)
        self.assertEqual(out[7]["angleSource"], "foldedCylinder")
        self.assertEqual(out[3]["angle_deg"], 90.0)

    def test_associated_skin_sets_direction(self):
        # DCU: Fusion reports DOWN for all; B5/B6/B8 fold to the other skin.
        bends = [{"id": i, "length_in": 1.0 + i, "direction": "DOWN", "flatPatternDirection": "DOWN",
                  "chainDepth": 0, "foldedSkin": 1 if i in (5, 6, 8) else 0} for i in range(1, 9)]
        skins = [{"length_in": 99.0, "skin": 0, "featureOrder": 0, "adjacent": []}]
        out = {b["id"]: b["direction"] for b in EXPORTER._apply_folded_skin_directions(bends, skins)}
        self.assertEqual([i for i, d in out.items() if d == "UP"], [5, 6, 8])

    def test_second_pass_restores_and_reassigns(self):
        first = EXPORTER._associate_folded_measurements(bends(), CYLS)
        second = {b["id"]: b["angle_deg"] for b in EXPORTER._associate_folded_measurements(first, CYLS, FLAT)}
        self.assertEqual(second, {1: 141.0, 2: 107.0, 3: 90.0})

    @unittest.skipUnless(os.path.exists(DP_BRACKET), "DP Bracket asset missing")
    def test_panel_areas_from_exported_graph(self):
        graph = EXPORTER.read_bend_file(DP_BRACKET)["sheetMetalGraph"]
        areas = EXPORTER._bend_panel_areas(graph)
        self.assertEqual(sorted(areas), ["1", "2", "3"])
        self.assertAlmostEqual(areas["1"][1], 2.087, places=2)


if __name__ == "__main__":
    unittest.main()
